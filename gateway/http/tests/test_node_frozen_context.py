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
from gateway.http.frozen_chat_peer import FROZEN_CONTEXT_PEER_PATH, FrozenChatPeer
from gateway.http.frozen_context import ContextKind, FrozenContextStore
from gateway.http.node import create_app
from gateway.http.tests.frozen_chat_peer_fixture import (
    ARCHIVE,
    CLUSTER,
    OWNERS,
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
    inspector: dict[str, object] = {
        "state": "ready",
        "alias": remote.alias,
        "agent": remote.agent,
        "owner": remote.home.name,
        "manifest_sha256": remote.manifest_sha256,
        "harness": "claude_code",
        "spawned_at": _STAMP,
        "llm_model": None,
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
        (remote.alias, "ongoing"): blank,
        (remote.alias, "to-user"): _document("## Verified remote document"),
        (remote.alias, "inspector"): inspector,
    }
    contexts: dict[str, FrozenContextStore] = {}
    certificates: dict[str, tuple[Path, Path]] = {}
    for fixture in (entry, remote):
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
        await _assert_browser(browser, unauthenticated, entry, remote, other, documents)
        await _assert_denials(relay, entry, remote, other, gateway, mutual, server)
        _ = (owner.directory / remote.agent / "to-user.json").write_bytes(b'{"mutated":true}')
        assert (await browser.get(_path(remote, "to-user"))).status_code == 503
        running.terminate()
        _ = await running.wait()
        assert (await browser.get(_path(remote, "inspector"))).status_code == 503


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
