import asyncio
import socket
import ssl
import sys
from contextlib import AsyncExitStack, ExitStack
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import BinaryIO

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import TypeAdapter

from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from gateway.http.frozen_chat import FrozenChatEvidenceError, FrozenChatStore
from gateway.http.frozen_chat_peer import (
    FROZEN_CONTEXT_PEER_PATH,
    FROZEN_STATUS_PEER_PATH,
    FrozenChatPeer,
)
from gateway.http.frozen_context import ContextKind, FrozenContextStore
from gateway.http.node import create_app
from gateway.http.node_status import NodeStatusSnapshot
from gateway.http.tests.frozen_chat_peer_fixture import (
    ARCHIVE,
    CLUSTER,
    OWNERS,
    TIMESTAMP,
    FrozenPeerFixture,
    build_frozen_chat_peers,
    save_fixture,
)
from gateway.http.tests.frozen_context_fixture import (
    context_test_ca,
    context_test_leaf,
    write_context_shard,
)
from gateway.http.tests.node_fixture import get_when, serve_fixture

_STAMP = "2026-12-13T08:30:00Z"
_EXPIRES = datetime(2037, 1, 1, tzinfo=UTC)
_FIXTURE_INGRESS = "fixture-gateway"
_FIXTURE_OWNER = "fixture-owner"
_HTTP_AUTH = {"Authorization": f"Bearer {_FIXTURE_INGRESS}"}
_JSON = TypeAdapter(dict[str, object])


def _origins(scheme: str) -> dict[str, str]:
    with ExitStack() as sockets:
        destinations: dict[str, str] = {}
        for owner in OWNERS:
            sock = sockets.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            destinations[owner] = f"{scheme}://127.0.0.1:{sock.getsockname()[1]}"
        return destinations


def _chat(fixture: FrozenPeerFixture) -> FrozenChatStore:
    return FrozenChatStore.load(
        fixture.shard,
        operator_key=bytes.fromhex(fixture.operator_key),
        cluster=CLUSTER,
        archive_sha256=ARCHIVE,
        manifest_sha256=fixture.manifest_sha256,
        euid=fixture.home.stat().st_uid,
    )


def _document(body: str) -> dict[str, object]:
    return {
        "state": "ready",
        "content": body,
        "modified_at": _STAMP,
        "version": body_digest(body.encode()),
    }


def _activity_window(alias: str, hours: int | None) -> dict[str, object]:
    return {
        "agent_id": int(alias),
        "window_hours": hours,
        "applied_window_hours": hours,
        "cost": {
            "cost_usd": 4.25,
            "cost_usd_api": 4.25,
            "cost_usd_subscription": 0.0,
            "unpriced_calls": 1,
            "unpriced_calls_api": 1,
            "unpriced_calls_subscription": 0,
            "llm_calls": 2,
            "incomplete_usage_reports": 0,
            "tokens_in": 1000,
            "tokens_out": 750,
            "tokens_cached": 0,
            "tokens_reasoning": 0,
            "cache_hit_pct": None,
        },
    }


def _inspector(fixture: FrozenPeerFixture) -> dict[str, object]:
    return {
        "state": "ready",
        "alias": fixture.alias,
        "agent": fixture.agent,
        "owner": fixture.home.name,
        "manifest_sha256": fixture.manifest_sha256,
        "harness": "claude_code",
        "spawned_at": _STAMP,
        "llm_model": None,
    }


async def _start_context_peer(
    fixture: FrozenPeerFixture,
    context: FrozenContextStore,
    endpoint: str,
    cert: Path,
    key: Path,
    env: dict[str, str],
    log: BinaryIO,
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "gateway.http.frozen_chat_peer",
        *fixture.flags(),
        "--host",
        "127.0.0.1",
        "--port",
        str(httpx.URL(endpoint).port),
        "--frozen-chat-context-directory",
        str(context.directory),
        "--frozen-chat-context-manifest-sha256",
        context.index_sha256,
        "--frozen-chat-context-client-ca-file",
        "ca.pem",
        "--tls-cert-file",
        str(cert),
        "--tls-key-file",
        str(key),
        env=env,
        stdout=log,
        stderr=log,
    )


def _path(fixture: FrozenPeerFixture, kind: str, *, alias: str | None = None) -> str:
    value = fixture.alias if alias is None else alias
    return f"/api/node/chat/agents/{value}/context/{kind}?manifest_sha256={fixture.manifest_sha256}"


async def test_context_uses_operator_scope_and_mtls_owner_without_copying_documents(
    tmp_path: Path,
) -> None:
    operator = Ed25519PrivateKey.generate()
    ca = context_test_ca()
    endpoints = _origins("https")
    fixtures = build_frozen_chat_peers(
        tmp_path.resolve(),
        _origins("http"),
        operator=operator,
        ca=ca[0].public_bytes(serialization.Encoding.PEM),
    )
    entry, remote, other = (fixtures[name] for name in OWNERS[:3])
    inspector = _inspector(remote) | {
        "activity": {
            "as_of": TIMESTAMP,
            "windows": [_activity_window(remote.alias, hours) for hours in (None, 0, 1, 24, 168)],
        }
    }
    absent: dict[str, object] = {
        "state": "empty",
        "content": None,
        "modified_at": None,
        "version": None,
    }
    blank = absent | {"modified_at": _STAMP, "version": body_digest(b" \n")}
    documents: dict[tuple[str, ContextKind], dict[str, object]] = {
        (entry.alias, "ongoing"): absent,
        (entry.alias, "inspector"): _inspector(entry),
        (remote.alias, "ongoing"): blank,
        (remote.alias, "to-user"): _document("## Verified remote document"),
        (remote.alias, "inspector"): inspector,
    }
    contexts: dict[str, FrozenContextStore] = {}
    certificates: dict[str, tuple[Path, Path]] = {}
    for fixture in fixtures.values():
        node = fixture.home.name
        cert, key = context_test_leaf(fixture.home, "peer", ca)
        certificates[node] = (cert, key)
        profile = _JSON.validate_json(fixture.profile.read_bytes())
        profile.update(
            context_peer_client_cert_file=cert.name,
            context_peer_client_key_file=key.name,
            context_endpoints={name: url for name, url in endpoints.items() if name != node},
        )
        save_fixture(fixture.profile, canonical_json(profile))
        chat = _chat(fixture)
        directory = fixture.home / "context"
        pin = write_context_shard(
            directory, chat, operator, owner=node, expires_at=_EXPIRES, documents=documents
        )
        contexts[node] = FrozenContextStore.load(
            directory, chat, index_sha256=pin, clock=partial(datetime.now, UTC)
        )
    gateway = contexts[entry.home.name]
    owner = contexts[remote.home.name]
    assert gateway.index_sha256 == owner.index_sha256
    assert not (gateway.directory / remote.agent).exists()
    relay = FrozenChatPeer.load(
        gateway.chat, entry.home, entry.profile, nonce=lambda: "d" * 64, context=gateway
    )
    app = create_app(
        "http://127.0.0.1:1",
        gateway_token=_FIXTURE_INGRESS,
        owner_token=_FIXTURE_OWNER,
        frozen_chat=gateway.chat,
        frozen_chat_relay=relay,
        frozen_context=gateway,
        frozen_context_relay=relay,
        status_peer=relay,
    )
    server = endpoints[remote.home.name]
    cert, key = certificates[remote.home.name]
    tls = ssl.create_default_context(cafile=str(remote.home / "ca.pem"))
    entry_cert, entry_key = certificates[entry.home.name]
    async with AsyncExitStack() as stack:
        browser = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://browser",
                headers=_HTTP_AUTH,
            )
        )
        unauthenticated = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://browser",
            )
        )
        no_certificate = await stack.enter_async_context(
            httpx.AsyncClient(trust_env=False, verify=tls)
        )
        trust = ssl.create_default_context(cafile=str(remote.home / "ca.pem"))
        trust.load_cert_chain(entry_cert, entry_key)
        mutual = await stack.enter_async_context(httpx.AsyncClient(trust_env=False, verify=trust))
        running = await stack.enter_async_context(
            serve_fixture(
                remote.home,
                "context-peer.log",
                partial(_start_context_peer, remote, owner, server, cert, key),
            )
        )
        _ = await get_when(mutual, server, lambda response: response.status_code == 404)
        with pytest.raises(httpx.RequestError):
            _ = await no_certificate.get(server)
        await _start_remaining_status_peers(
            stack, mutual, endpoints, fixtures, contexts, certificates
        )
        await _assert_browser(browser, unauthenticated, entry, remote, other, documents)
        await _assert_denials(relay, entry, remote, other, gateway, mutual, server)
        await _assert_status_matrix(browser, unauthenticated, entry, remote)
        await _assert_status_denials(relay, entry, remote, mutual, server)
        await _assert_peer_down(browser, owner, entry, remote, running)


async def _start_remaining_status_peers(
    stack: AsyncExitStack,
    client: httpx.AsyncClient,
    endpoints: dict[str, str],
    fixtures: dict[str, FrozenPeerFixture],
    contexts: dict[str, FrozenContextStore],
    certificates: dict[str, tuple[Path, Path]],
) -> None:
    for node in OWNERS[2:]:
        fixture = fixtures[node]
        cert, key = certificates[node]
        start = partial(_start_context_peer, fixture, contexts[node], endpoints[node], cert, key)
        _ = await stack.enter_async_context(serve_fixture(fixture.home, "status-peer.log", start))
        _ = await get_when(client, endpoints[node], lambda response: response.status_code == 404)


async def _assert_peer_down(
    browser: httpx.AsyncClient,
    owner: FrozenContextStore,
    entry: FrozenPeerFixture,
    remote: FrozenPeerFixture,
    running: asyncio.subprocess.Process,
) -> None:
    _ = (owner.directory / remote.agent / "to-user.json").write_bytes(b'{"mutated":true}')
    assert (await browser.get(_path(remote, "to-user"))).status_code == 503
    running.terminate()
    _ = await running.wait()
    assert (await browser.get(_path(remote, "inspector"))).status_code == 503
    response = await browser.get(_status_path(entry))
    assert response.status_code == 200
    nodes = {
        node.node: node.state
        for node in NodeStatusSnapshot.model_validate_json(response.content).nodes
    }
    assert nodes[remote.home.name] == "unavailable" and nodes[entry.home.name] == "responding"
    assert sum(state == "responding" for state in nodes.values()) == 3


async def _assert_browser(
    browser: httpx.AsyncClient,
    unauthenticated: httpx.AsyncClient,
    entry: FrozenPeerFixture,
    remote: FrozenPeerFixture,
    other: FrozenPeerFixture,
    documents: dict[tuple[str, ContextKind], dict[str, object]],
) -> None:
    assert (await unauthenticated.get(_path(remote, "to-user"))).status_code == 401
    assert (await browser.get(_path(remote, "to-user", alias="404"))).status_code == 404
    assert (await browser.get(_path(other, "ongoing"))).status_code == 503
    assert (await browser.get(_path(remote, "to-user") + "&file=/etc/passwd")).status_code == 409
    assert (await browser.get(_path(remote, "to-user").split("?")[0])).status_code == 409
    assert (await browser.post(_path(remote, "ongoing"), content=b"{}")).status_code == 405
    doc_result = await browser.get(_path(remote, "to-user"))
    assert doc_result.status_code == 200 and doc_result.headers["cache-control"] == "no-store"
    assert _JSON.validate_json(doc_result.content) == documents[(remote.alias, "to-user")]
    assert (
        _JSON.validate_json((await browser.get(_path(remote, "ongoing"))).content)
        == documents[(remote.alias, "ongoing")]
    )
    assert (
        _JSON.validate_json((await browser.get(_path(entry, "ongoing"))).content)
        == documents[(entry.alias, "ongoing")]
    )
    read_facts = _JSON.validate_json((await browser.get(_path(remote, "inspector"))).content)
    assert (
        read_facts == documents[(remote.alias, "inspector")]
        and "reasoning_effort" not in read_facts
    )
    legacy_facts = _JSON.validate_json((await browser.get(_path(entry, "inspector"))).content)
    assert legacy_facts == documents[(entry.alias, "inspector")]
    assert "activity" not in legacy_facts


async def _assert_denials(
    relay: FrozenChatPeer,
    entry: FrozenPeerFixture,
    remote: FrozenPeerFixture,
    other: FrozenPeerFixture,
    gateway: FrozenContextStore,
    client: httpx.AsyncClient,
    server: str,
) -> None:
    key = gateway.key(remote.alias, "to-user")
    request = relay._context_request(gateway, key)
    message = _JSON.validate_json(request.wire())
    url = server + FROZEN_CONTEXT_PEER_PATH
    cases: tuple[tuple[dict[str, object], int], ...] = (
        ({"principal": "agent:unapproved"}, 403),
        ({"expires_at": _STAMP}, 403),
        ({"context_manifest_sha256": "0" * 64}, 403),
        ({"agent": other.agent}, 404),
        ({"audience": other.home.name}, 403),
    )
    for change, status in cases:
        encoded = canonical_json(message | change)
        wire = canonical_json(
            {"payload": encoded.decode(), "signature": entry.signer.sign(encoded).hex()}
        )
        result = await client.post(url, content=wire)
        assert result.status_code == status


def _status_path(fixture: FrozenPeerFixture) -> str:
    return f"/api/node/status?manifest_sha256={fixture.manifest_sha256}"


async def _assert_status_matrix(
    browser: httpx.AsyncClient,
    unauthenticated: httpx.AsyncClient,
    entry: FrozenPeerFixture,
    remote: FrozenPeerFixture,
) -> None:
    url = _status_path(entry)
    assert (await unauthenticated.get(url)).status_code == 401
    assert (await browser.get("/api/node/status")).status_code == 409
    assert (await browser.get(url + "&owner=somewhere-else")).status_code == 409
    assert (await browser.post(url, json={})).status_code == 405
    response = await browser.get(url)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    _assert_owner_observations(
        NodeStatusSnapshot.model_validate_json(response.content), entry, remote
    )


def _assert_owner_observations(
    result: NodeStatusSnapshot, entry: FrozenPeerFixture, remote: FrozenPeerFixture
) -> None:
    nodes = {node.node: node for node in result.nodes}
    assert set(nodes) == set(OWNERS)
    assert result.full_cluster_status == "unavailable"
    assert all(node.agent_count is None and node.up_since_at is None for node in nodes.values())
    assert nodes[entry.home.name].state == nodes[remote.home.name].state == "responding"
    assert [(service.service, service.state) for service in nodes[entry.home.name].services] == [
        ("entry_gateway", "responding"),
        ("local_agent_owner", "unverified"),
    ]
    assert [(service.service, service.state) for service in nodes[remote.home.name].services] == [
        ("archive_owner_peer", "responding")
    ]
    assert all(node.state == "responding" for node in nodes.values())
    assert all(node.observed_at is not None for node in nodes.values())


async def _assert_status_denials(
    relay: FrozenChatPeer,
    entry: FrozenPeerFixture,
    remote: FrozenPeerFixture,
    client: httpx.AsyncClient,
    server: str,
) -> None:
    request = relay._status_request(remote.home.name)
    message = _JSON.validate_json(request.wire())
    url = server + FROZEN_STATUS_PEER_PATH
    cases: tuple[dict[str, object], ...] = (
        {"principal": "agent:unapproved"},
        {"expires_at": _STAMP},
        {"manifest_sha256": "0" * 64},
        {"context_manifest_sha256": "0" * 64},
        {"audience": entry.home.name},
        {"membership_sha256": "0" * 64},
    )
    for change in cases:
        encoded = canonical_json(message | change)
        envelope = canonical_json(
            {"payload": encoded.decode(), "signature": entry.signer.sign(encoded).hex()}
        )
        assert (await client.post(url, content=envelope)).status_code == 403


def test_context_rejects_expired_index_and_symlink_blob(tmp_path: Path) -> None:
    operator = Ed25519PrivateKey.generate()
    fixture = build_frozen_chat_peers(tmp_path.resolve(), _origins("http"), operator=operator)[
        OWNERS[0]
    ]
    chat = _chat(fixture)
    root = fixture.home / "context"
    pin = write_context_shard(
        root,
        chat,
        operator,
        owner=fixture.home.name,
        expires_at=_EXPIRES,
        documents={(fixture.alias, "to-user"): _document("Synthetic source")},
    )
    with pytest.raises(FrozenChatEvidenceError, match="index"):
        _ = FrozenContextStore.load(root, chat, index_sha256=pin, clock=lambda: _EXPIRES)
    context = FrozenContextStore.load(
        root, chat, index_sha256=pin, clock=lambda: _EXPIRES - timedelta(days=1)
    )
    target = root / fixture.agent / "to-user.json"
    same_bytes = target.with_name("target.json")
    _ = target.rename(same_bytes)
    target.symlink_to(same_bytes)
    with pytest.raises(FrozenChatEvidenceError, match="source"):
        _ = context.read(context.key(fixture.alias, "to-user"), owner=fixture.home.name)


@pytest.mark.parametrize(
    "invalid",
    (
        "cut",
        "naive-cut",
        "agent",
        "missing-window",
        "duplicate-window",
        "mismatched-window",
        "boolean-window",
        "negative",
        "infinite",
        "nan",
        "coercive-count",
        "cache-rate",
        "missing-cost",
    ),
)
def test_inspector_rejects_invalid_signed_activity(tmp_path: Path, invalid: str) -> None:
    operator = Ed25519PrivateKey.generate()
    fixture = build_frozen_chat_peers(tmp_path.resolve(), _origins("http"), operator=operator)[
        OWNERS[0]
    ]
    chat = _chat(fixture)
    windows = [_activity_window(fixture.alias, hours) for hours in (None, 0, 1, 24, 168)]
    activity: dict[str, object] = {"as_of": TIMESTAMP, "windows": windows}
    if invalid == "cut":
        activity["as_of"] = _STAMP
    elif invalid == "naive-cut":
        activity["as_of"] = TIMESTAMP.removesuffix("Z")
    elif invalid == "agent":
        windows[0]["agent_id"] = int(fixture.alias) + 1
    elif invalid == "missing-window":
        _ = windows.pop()
    elif invalid == "duplicate-window":
        windows[-1] = windows[-2]
    elif invalid == "mismatched-window":
        windows[2]["applied_window_hours"] = 24
    elif invalid == "boolean-window":
        windows[2]["window_hours"] = True
    else:
        _change_cost(windows[0], invalid)
    root = fixture.home / "context"
    pin = write_context_shard(
        root,
        chat,
        operator,
        owner=fixture.home.name,
        expires_at=_EXPIRES,
        documents={(fixture.alias, "inspector"): _inspector(fixture) | {"activity": activity}},
    )
    store = FrozenContextStore.load(root, chat, index_sha256=pin, clock=partial(datetime.now, UTC))
    with pytest.raises(FrozenChatEvidenceError):
        _ = store.read(store.key(fixture.alias, "inspector"), owner=fixture.home.name)


def _change_cost(window: dict[str, object], kind: str) -> None:
    cost = _JSON.validate_python(window["cost"])
    if kind == "missing-cost":
        del cost["incomplete_usage_reports"]
    else:
        field, value = {
            "negative": ("tokens_out", -1),
            "infinite": ("cost_usd", float("inf")),
            "nan": ("cost_usd_subscription", float("nan")),
            "coercive-count": ("llm_calls", "2"),
            "cache-rate": ("cache_hit_pct", 101.0),
        }[kind]
        cost[field] = value
    window["cost"] = cost
