import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import cast

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.incarnation.prior_messages import install_prior_chat_schema
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import PeerRequest, body_digest, canonical_json
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    configure_node,
    get_when,
    operator_key,
    serve_fixture,
    start_gateway,
    start_owner,
)

_AGENT_ROUTE = f"/api/node/agents/{AGENT}"
_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])
_LOST_KEY = operator_key("operator-relay-lost-ack")
_LIVE_AGENTS = "/api/node/chat/live/agents"
_LIVE_TARGET = _AGENT_ROUTE


def _operator_grant(ingress: str, actions: list[str]) -> dict[str, JsonValue]:
    scope = canonical_json(
        {
            "domain": "meiva.operator-peer-grant.v1",
            "cluster": CLUSTER,
            "ingress": ingress,
            "audience": "mini",
            "agent": str(AGENT),
            "generation": 0,
            "actions": actions,
        }
    )
    return {"payload": scope.decode(), "signature": KEYS["operator"].sign(scope).hex()}


def _configs(
    source: Path,
    target: Path,
    source_port: int,
    target_port: int,
    source_peer: int,
    target_peer: int,
    proxy_port: int,
    *,
    actions: list[str] | None = None,
) -> tuple[Path, Path]:
    grant = _operator_grant("air", ["timeline", "send", "cancel"] if actions is None else actions)
    origin_config = configure_node(source, source_port, legacy_aliases=True)
    owner_config = configure_node(target, target_port, legacy_aliases=True)
    for home, path, node, peer, endpoints in (
        (source, origin_config, "air", source_peer, {"mini": f"http://127.0.0.1:{proxy_port}"}),
        (target, owner_config, "mini", target_peer, {}),
    ):
        keyfile = home / "node-key"
        _ = keyfile.write_text(KEYS[node].private_bytes_raw().hex())
        keyfile.chmod(0o600)
        config = _VALUES.validate_json(path.read_bytes())
        config["node"] = node
        config["peer"] = {
            "host": "127.0.0.1",
            "port": peer,
            "node_key_file": str(keyfile),
            "endpoints": dict[str, JsonValue](endpoints),
        }
        config["operator_peer_grants"] = [grant]
        if node == "air":
            (fixture,) = _ROWS.validate_python(config["agents"])
            config["routes"] = [{"agent": str(AGENT), "placement": fixture["placement"]}]
            config["agents"] = []
        _ = path.write_text(json.dumps(config), encoding="utf-8")
    return origin_config, owner_config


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


def _timeline(response: httpx.Response) -> list[dict[str, JsonValue]]:
    assert response.status_code == 200, response.text
    return _ROWS.validate_python(_VALUES.validate_json(response.content)["entries"])


class _FaultProxy:
    def __init__(self, owner_peer: int) -> None:
        self.lost_attempts = 0
        self.downstream = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{owner_peer}", trust_env=False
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
            response = await self.downstream.request(method, route, content=body)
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
    membership = verify_document(signed_membership()).revision
    origin = signed_origin()
    now = datetime.now(UTC)
    for sender, audience, head, at in (
        ("mba", "mini", origin.digest(), now),
        ("air", "mba", origin.digest(), now),
        ("air", "mini", "f" * 64, now),
        ("air", "mini", origin.digest(), now - timedelta(minutes=2)),
    ):
        body = canonical_json(
            {
                "action": "send",
                "membership_version": membership.version,
                "membership_digest": membership.digest,
                "nonce": "1" * 64,
                "issued_at": at.isoformat().replace("+00:00", "Z"),
                "head": head,
                "values": {
                    "agent": str(AGENT),
                    "content": "outside the authorized fixture scope",
                    "operation_key": "must-never-commit",
                },
            }
        )
        unsigned = PeerRequest(
            CLUSTER, sender, audience, AGENT, 0, "operator.call", body_digest(body), b""
        )
        envelope = replace(unsigned, signature=KEYS[sender].sign(unsigned.signing_bytes()))
        response = await peer.post(
            "/owner-local/operator-peer",
            content=canonical_json(
                {
                    "envelope": envelope.signing_bytes().decode(),
                    "signature": envelope.signature.hex(),
                    "body": body.decode(),
                }
            ),
        )
        assert response.status_code == 403, response.text


async def _verify_default_off(source: Path, origin: Path, client: httpx.AsyncClient) -> None:
    config = _VALUES.validate_json(origin.read_bytes())
    _ = config.pop("operator_peer_grants")
    inactive = source / "operator-disabled.json"
    _ = inactive.write_text(json.dumps(config))
    async with serve_fixture(source, "disabled.log", partial(start_owner, source, inactive)):
        _ = await get_when(client, "/api/node/agents", lambda r: r.status_code == 200)
        assert (await _send(client, "not-granted", "must be refused")).status_code == 404
        assert (await client.get(_LIVE_AGENTS)).json() == {"agents": []}
        assert (await _scoped_send(client, "no-scope", "must be refused")).status_code == 404
        assert (await client.get(f"{_AGENT_ROUTE}/timeline")).status_code == 404


async def _verify_cancel(client: httpx.AsyncClient, timeline: str) -> None:
    posted = await _send(client, "operator-relay-cancel", "wait")
    assert posted.status_code == 200
    inbox_id = _VALUES.validate_json(posted.content)["inbox_id"]
    _ = await get_when(
        client,
        timeline,
        lambda r: any(
            entry["inbox_id"] == inbox_id and entry["status"] == "running" for entry in _timeline(r)
        ),
    )
    recent = await client.get(timeline, params={"order": "desc", "limit": 1})
    [latest] = _timeline(recent)
    assert latest["inbox_id"] == inbox_id and latest["input_source"] == "operator"
    assert _VALUES.validate_json(recent.content)["next_before_id"] == inbox_id
    older = await client.get(
        f"{_LIVE_TARGET}/timeline?order=desc&generation=0&before_id={inbox_id}"
    )
    [prior] = _timeline(older)
    assert prior["input"] == "delivered once" and prior["input_source"] == "operator"
    assert _VALUES.validate_json(older.content)["next_before_id"] is None

    stop = f"{_LIVE_TARGET}/turns/{inbox_id}/cancel?generation=0"
    assert (await client.post(stop, json={"generation": 1})).status_code == 409
    cancelled = await client.post(stop, json={"generation": 0})
    assert cancelled.status_code == 200, cancelled.text
    assert _VALUES.validate_json(cancelled.content)["cancel_requested"] is True


def _assert_live(
    response: httpx.Response, *, submit: bool, stop: bool, alias: str | None = "42"
) -> None:
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert _VALUES.validate_json(response.content) == {
        "agents": [
            {
                "agent": str(AGENT),
                "alias": alias,
                "generation": 0,
                "harness": "claude_code",
                "node": "mini",
                "capabilities": {"submit": submit, "stop": stop},
            }
        ],
    }


async def _assert_lost_ack(client: httpx.AsyncClient, timeline: str, proxy: _FaultProxy) -> None:
    _ = await get_when(client, timeline, lambda r: r.status_code == 200)
    _assert_live(await client.get(_LIVE_AGENTS), submit=True, stop=True)
    dropped = await _scoped_send(client, _LOST_KEY, "delivered once")
    assert dropped.status_code == 503
    _ = await get_when(
        client,
        timeline,
        lambda r: any(
            e["status"] == "completed" and e["input"] == "delivered once" for e in _timeline(r)
        ),
    )
    assert proxy.lost_attempts == 1
    await _verify_peer_denials(proxy.downstream)
    assert len(_timeline(await client.get(timeline))) == 1


async def _assert_explicit_replay(
    client: httpx.AsyncClient, timeline: str, proxy: _FaultProxy
) -> None:
    _ = await get_when(client, timeline, lambda r: r.status_code == 200)
    assert proxy.lost_attempts == 1
    replayed = await _scoped_send(client, _LOST_KEY, "delivered once")
    assert replayed.status_code == 200
    receipt = _VALUES.validate_json(replayed.content)
    assert receipt["inserted"] is False and proxy.lost_attempts == 2
    assert len(_timeline(await client.get(timeline))) == 1
    assert (await _scoped_send(client, _LOST_KEY, "different")).status_code == 409

    await _verify_cancel(client, timeline)


async def test_operator_relay_real_nodes_drop_ack_cold_retry_and_cancel(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    origin_port, owner_port, origin_peer, owner_peer, proxy_port, gateway_port = tuple(
        unused_tcp_port_factory() for _ in range(6)
    )
    origin, owner = _configs(
        source, target, origin_port, owner_port, origin_peer, owner_peer, proxy_port
    )
    proxy = _FaultProxy(owner_peer)
    relay = await asyncio.start_server(proxy.receive, "127.0.0.1", proxy_port)
    receiver = partial(start_owner, target, owner)
    ingress = partial(start_owner, source, origin)
    timeline = f"{_AGENT_ROUTE}/timeline"
    async with (
        relay,
        proxy.downstream,
        serve_fixture(
            source, "gateway.log", partial(start_gateway, source, gateway_port, origin_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
            trust_env=False,
            timeout=10,
        ) as client,
    ):
        await _verify_default_off(source, origin, client)
        async with serve_fixture(source, "ingress.log", ingress):
            _ = await get_when(client, "/api/node/agents", lambda r: r.status_code == 200)
            assert (await _send(client, "offline-before-start", "not delivered")).status_code == 503
            assert (await client.get(timeline)).status_code == 503
            assert (await client.get(_LIVE_AGENTS)).json() == {"agents": []}

        async with (
            serve_fixture(target, "owner.log", receiver),
            serve_fixture(source, "ingress.log", ingress),
        ):
            await _assert_lost_ack(client, timeline, proxy)

        async with serve_fixture(target, "owner.log", receiver):
            assert proxy.lost_attempts == 1
            async with serve_fixture(source, "ingress.log", ingress):
                await _assert_explicit_replay(client, timeline, proxy)

    for origin_dir, expected in ((source, False), (target, True)):
        db = origin_dir / "state" / "agents" / str(AGENT) / "agent.db"
        with read_transaction(db, timeout_s=3) as conn:
            table = object_of(
                conn.execute("SELECT 1 FROM sqlite_schema WHERE name='owner_inbox'").fetchone
            )
            assert (table is not None) == expected
            if expected:
                (count,) = cast(
                    tuple[int], conn.execute("SELECT count(*) FROM owner_inbox").fetchone()
                )
                assert count == 2


@pytest.mark.parametrize("legacy_aliases", [False, True], ids=["signed-birth", "original-alias"])
async def test_operator_live_agents_requires_a_local_grant_and_reports_each_action(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int], legacy_aliases: bool
) -> None:
    home = tmp_path.resolve()
    operator_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(
        home, operator_port, legacy_aliases=legacy_aliases, birth=not legacy_aliases
    )
    candidate = _VALUES.validate_json(config.read_bytes())
    candidate["operator_peer_grants"] = [_operator_grant("mini", ["timeline", "send"])]
    _ = config.write_text(json.dumps(candidate))
    async with (
        serve_fixture(home, "owner.log", partial(start_owner, home, config)),
        serve_fixture(
            home, "gateway.log", partial(start_gateway, home, gateway_port, operator_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}", trust_env=False, timeout=10
        ) as client,
    ):
        _ = await get_when(client, _LIVE_AGENTS, lambda response: response.status_code == 401)
        client.headers["Authorization"] = f"Bearer {GATEWAY_TOKEN}"
        _assert_live(
            await get_when(client, _LIVE_AGENTS, lambda response: response.status_code == 200),
            submit=True,
            stop=False,
            alias="42" if legacy_aliases else None,
        )
        assert (await client.get("/api/node/chat/agents")).status_code == 404
        if not legacy_aliases:
            assert (await client.get("/api/node/agents/aliases/42")).status_code == 404
        assert (await client.get(f"{_LIVE_TARGET}/timeline?generation=1")).status_code == 409
        assert (
            await _scoped_send(client, operator_key("stale-scope"), "must be refused", generation=1)
        ).status_code == 409
        rejected = await _scoped_send(client, "before-admission", "")
        assert rejected.status_code == 422
        assert rejected.headers["X-Meiva-Inbox-Disposition"] == "rejected-before-admission"
        assert _timeline(await client.get(f"{_LIVE_TARGET}/timeline?generation=0")) == []
        assert (await client.post(_LIVE_AGENTS)).status_code == 405
        assert (
            await _send(client, "local-signed-capability", "runnable target")
        ).status_code == 200
        assert (
            await client.post(f"{_AGENT_ROUTE}/turns/1/cancel", json={"generation": 0})
        ).status_code == 404


async def _next_event(lines: AsyncIterator[str]) -> tuple[str, dict[str, JsonValue]]:
    async for line in lines:
        if line.startswith("event: "):
            body = await anext(lines)
            assert body.startswith("data: ")
            return line.removeprefix("event: "), _VALUES.validate_json(body.removeprefix("data: "))
    raise AssertionError("Live Chat stream closed before the expected event")


async def _assert_visible_provider_chunks(lines: AsyncIterator[str]) -> None:
    head, _ = await _next_event(lines)
    assert head == "timeline_head"
    for index, text in enumerate(("first ", "second")):
        name, body = await _next_event(lines)
        assert name == "runtime_draft"
        assert body == {
            "kind": "runtime_draft",
            "inbox_id": "1",
            "block": 1,
            "index": index,
            "text": text,
        }


async def test_live_chat_stream_forwards_only_scoped_provider_drafts(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = (tmp_path / "source").resolve(), (tmp_path / "target").resolve()
    source.mkdir()
    target.mkdir()
    origin_port, owner_port, origin_peer, owner_peer, source_gateway, target_gateway = (
        unused_tcp_port_factory() for _ in range(6)
    )
    origin, owner = _configs(
        source, target, origin_port, owner_port, origin_peer, owner_peer, owner_peer
    )
    target_config = _VALUES.validate_json(owner.read_bytes())
    target_config["operator_peer_grants"] = [
        _operator_grant("air", ["timeline", "send", "cancel"]),
        _operator_grant("mini", ["timeline", "send", "cancel"]),
    ]
    _ = owner.write_text(json.dumps(target_config))
    async with (
        serve_fixture(source, "source-runner.log", partial(start_owner, source, origin)),
        serve_fixture(target, "target-runner.log", partial(start_owner, target, owner)),
        serve_fixture(
            source,
            "source-gateway.log",
            partial(start_gateway, source, source_gateway, origin_port),
        ),
        serve_fixture(
            target, "target-gateway.log", partial(start_gateway, target, target_gateway, owner_port)
        ),
        httpx.AsyncClient(trust_env=False, timeout=10) as client,
    ):
        await _exercise_live_chat(client, source_gateway, target_gateway, target)


async def _exercise_live_chat(
    client: httpx.AsyncClient, source_gateway: int, target_gateway: int, target: Path
) -> None:
    ingress = f"http://127.0.0.1:{source_gateway}"
    owner = f"http://127.0.0.1:{target_gateway}"
    watch = f"{_AGENT_ROUTE}/stream?generation=0"
    await _authorize_live_chat(client, ingress, watch)
    async with client.stream("GET", f"{ingress}{watch}") as remote:
        assert remote.status_code == 200
        assert remote.headers["cache-control"] == "no-store, no-transform"
        assert remote.headers["x-accel-buffering"] == "no"
        remote_lines = remote.aiter_lines()
        assert (await _next_event(remote_lines))[0] == "reset"
        async with client.stream("GET", f"{owner}{watch}") as local:
            local_lines = local.aiter_lines()
            assert (await _next_event(local_lines))[0] == "reset"
            reply = await client.post(
                f"{ingress}{_AGENT_ROUTE}/inbox?generation=0",
                json={
                    "operation_key": "node-send-v2:0eecd107-02df-42a4-a65c-77e6ee7f75aa",
                    "content": "fixture stream reply",
                },
            )
            assert reply.status_code == 200, reply.text
            await _assert_visible_provider_chunks(local_lines)
            await _assert_visible_provider_chunks(remote_lines)
            before = _timeline(await client.get(f"{ingress}{_AGENT_ROUTE}/timeline?generation=0"))
            assert before[0]["reply"] is None and before[0]["status"] == "running"
        async with client.stream("GET", f"{owner}{watch}") as reconnected:
            local_lines = reconnected.aiter_lines()
            assert (await _next_event(local_lines))[0] == "reset"
            (workspace_dir,) = (target / "claude-config" / "projects").iterdir()
            (workspace_dir / "release-stream-fixture").touch()
            assert (await _next_event(local_lines))[0] == "timeline_head"
        assert (await _next_event(remote_lines))[0] == "timeline_head"
    after = _timeline(await client.get(f"{ingress}{_AGENT_ROUTE}/timeline?generation=0"))
    assert len(after) == 1
    assert after[0]["reply"] == "first second"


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
        await client.get(f"{ingress}/api/node/agents/{OTHER_AGENT}/stream?generation=0")
    ).status_code == 404


async def _assert_workspace_read(client: httpx.AsyncClient, workspace: Path) -> None:
    root = f"{_AGENT_ROUTE}/workspace"
    to_user = f"{root}/to-user?generation=0"
    ongoing = f"{root}/ongoing?generation=0"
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
    assert (await client.get(ongoing)).json() == {"content": None, "modified_at": None}
    _ = (workspace / "ongoing.md").write_text("latest work")
    assert _VALUES.validate_json((await client.get(ongoing)).content)["content"] == "latest work"
    assert (await client.get(to_user + "&file=unapproved")).status_code == 400
    assert (await client.get(f"{root}/other?generation=0")).status_code == 422
    assert (await client.get(f"{root}/to-user?generation=1")).status_code == 409
    assert (
        await client.get(to_user, headers={"Authorization": "Bearer forbidden"})
    ).status_code == 401
    doc.unlink()
    doc.symlink_to(workspace / "ongoing.md")
    assert (await client.get(to_user)).status_code == 503


async def test_workspace_documents_use_the_exact_signed_grant_on_both_nodes(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    origin_port, owner_port, origin_peer, owner_peer, gateway_port = (
        unused_tcp_port_factory() for _ in range(5)
    )
    granted = ["timeline", "workspace_document"]
    origin, owner = _configs(
        source,
        target,
        origin_port,
        owner_port,
        origin_peer,
        owner_peer,
        owner_peer,
        actions=granted,
    )
    ingress = partial(start_owner, source, origin)
    receiver = partial(start_owner, target, owner)
    document = f"{_AGENT_ROUTE}/workspace/to-user?generation=0"
    async with (
        serve_fixture(
            source, "gateway.log", partial(start_gateway, source, gateway_port, origin_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
    ):
        async with serve_fixture(source, "ingress.log", ingress):
            _ = await get_when(client, "/api/node/agents", lambda r: r.status_code == 200)
            assert (await client.get(document)).status_code == 503
        config = _VALUES.validate_json(origin.read_bytes())
        config["operator_peer_grants"] = [_operator_grant("air", ["timeline"])]
        _ = origin.write_bytes(_VALUES.dump_json(config))
        async with serve_fixture(source, "ingress.log", ingress):
            _ = await get_when(client, "/api/node/agents", lambda r: r.status_code == 200)
            assert (await client.get(document)).status_code == 403
        config["operator_peer_grants"] = [_operator_grant("air", granted)]
        _ = origin.write_bytes(_VALUES.dump_json(config))
        async with (
            serve_fixture(source, "ingress.log", ingress),
            serve_fixture(target, "owner.log", receiver),
        ):
            _ = await get_when(client, document, lambda r: r.status_code == 200)
            await _assert_workspace_read(client, target / "workspace")


async def test_workspace_documents_allow_local_granted_reads_without_a_peer(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    owner_port, gateway_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = configure_node(home, owner_port)
    data = _VALUES.validate_json(config.read_bytes())
    data["operator_peer_grants"] = [_operator_grant("mini", ["workspace_document"])]
    _ = config.write_bytes(_VALUES.dump_json(data))
    _ = (home / "workspace" / "to_user.md").write_text("local working document")
    document = f"{_AGENT_ROUTE}/workspace/to-user?generation=0"
    async with (
        serve_fixture(home, "owner.log", partial(start_owner, home, config)),
        serve_fixture(home, "gateway.log", partial(start_gateway, home, gateway_port, owner_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
    ):
        reply = await get_when(client, document, lambda r: r.status_code == 200)
        assert _VALUES.validate_json(reply.content)["content"] == "local working document"
        assert (await client.get(_LIVE_AGENTS)).json() == {"agents": []}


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
            "UPDATE owner_prior_chat_messages SET content = content || 'x' "
            "WHERE agent = ? AND generation = 0 AND position = 1",
            (str(AGENT),),
        )
    too_large = _VALUES.validate_json((await client.get(route)).content)
    assert "prior_messages" not in too_large and too_large["next_before_id"] is None
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE owner_prior_chat_messages SET agent = ?, content = substr(content, 1, 512) "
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
            "UPDATE owner_prior_chat_messages SET agent = ?, position = position + 4096 "
            "WHERE agent = ? AND generation = 0",
            (str(AGENT), str(OTHER_AGENT)),
        )
    invalid = _VALUES.validate_json((await client.get(route)).content)
    assert "prior_messages" not in invalid and invalid["next_before_id"] is None


def _seed_prior(database: Path, messages: list[dict[str, str]]) -> None:
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        install_prior_chat_schema(conn)
        _ = conn.executemany(
            "INSERT INTO owner_prior_chat_messages "
            "(agent, generation, position, id, role, content, created_at) "
            "VALUES (?, 0, ?, ?, ?, ?, ?)",
            [
                (str(AGENT), pos, row["id"], row["role"], row["content"], row["created_at"])
                for pos, row in enumerate(messages, start=1)
            ],
        )


async def _assert_prior_pagination(client: httpx.AsyncClient, database: Path) -> None:
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute("DELETE FROM owner_prior_chat_messages WHERE agent = ?", (str(AGENT),))
        _ = conn.execute(
            "INSERT INTO owner_prior_chat_messages "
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
            "UPDATE owner_prior_chat_messages SET id = printf('%064x', 10051) "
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
    origin_port, owner_port, origin_peer, owner_peer, gateway_port = (
        unused_tcp_port_factory() for _ in range(5)
    )
    origin, owner = _configs(
        source,
        target,
        origin_port,
        owner_port,
        origin_peer,
        owner_peer,
        owner_peer,
        actions=["timeline", "send"],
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
        serve_fixture(source, "ingress.log", partial(start_owner, source, origin)),
        serve_fixture(target, "receiver.log", partial(start_owner, target, owner)),
        serve_fixture(
            source, "gateway.log", partial(start_gateway, source, gateway_port, origin_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
    ):
        newest = f"{_AGENT_ROUTE}/timeline?order=desc&limit=1&generation=0"
        empty = await get_when(client, newest, lambda r: r.status_code == 200)
        assert _VALUES.validate_json(empty.content) == {"entries": [], "next_before_id": None}
        _seed_prior(database, messages)
        assert (
            await client.get(newest, headers={"Authorization": "Bearer forbidden"})
        ).status_code == 401
        await _assert_prior_pages(client, database, messages)
        await _assert_prior_pagination(client, database)
