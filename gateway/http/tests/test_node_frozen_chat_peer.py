import asyncio
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, ExitStack
from functools import partial
from pathlib import Path
from typing import BinaryIO, TypedDict

import httpx
import pytest
from pydantic import TypeAdapter

from base.cluster.authority.peer_contract.trust import canonical_json
from gateway.http.frozen_chat import FrozenChatEvidenceError, FrozenChatStore
from gateway.http.frozen_chat_peer import FROZEN_CHAT_PEER_PATH, FrozenChatPeer
from gateway.http.node import create_app
from gateway.http.tests.frozen_chat_peer_fixture import (
    ARCHIVE,
    CLUSTER,
    OWNERS,
    FrozenPeerFixture,
    build_frozen_chat_peers,
)
from gateway.http.tests.node_fixture import get_when, serve_fixture

_GATEWAY = "fixture-gateway"
_OWNER = "fixture-owner"
_AUTH = {"Authorization": f"Bearer {_GATEWAY}"}
_DIRECTORY = "/api/node/chat/agents"


class _TimelineRow(TypedDict):
    content: str | None


class _Timeline(TypedDict):
    entries: list[_TimelineRow]


_TIMELINE = TypeAdapter(_Timeline)


def _origins() -> dict[str, str]:
    with ExitStack() as sockets:
        result: dict[str, str] = {}
        for name in OWNERS:
            sock = sockets.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            result[name] = f"http://127.0.0.1:{sock.getsockname()[1]}"
        return result


async def _start(
    fixture: FrozenPeerFixture, url: str, env: dict[str, str], log: BinaryIO
) -> asyncio.subprocess.Process:
    port = httpx.URL(url).port
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "gateway.http.frozen_chat_peer",
        *fixture.flags(),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        env=env,
        stdout=log,
        stderr=log,
    )


def _relay(fixture: FrozenPeerFixture, euid: int) -> FrozenChatPeer:
    store = FrozenChatStore.load(
        fixture.shard,
        operator_key=bytes.fromhex(fixture.operator_key),
        cluster=CLUSTER,
        archive_sha256=ARCHIVE,
        manifest_sha256=fixture.manifest_sha256,
        euid=euid,
    )
    return FrozenChatPeer.load(store, fixture.home, fixture.profile, nonce=lambda: "b" * 64)


async def _browser(
    stack: AsyncExitStack, fixture: FrozenPeerFixture, euid: int
) -> httpx.AsyncClient:
    relay = _relay(fixture, euid)
    app = create_app(
        "http://127.0.0.1:1",
        gateway_token=_GATEWAY,
        owner_token=_OWNER,
        frozen_chat=relay.store,
        frozen_chat_relay=relay,
    )
    return await stack.enter_async_context(
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://browser", headers=_AUTH
        )
    )


type _Cluster = tuple[
    dict[str, FrozenPeerFixture],
    dict[str, asyncio.subprocess.Process],
    dict[str, httpx.AsyncClient],
    dict[str, str],
]


@pytest.fixture
async def cluster(tmp_path: Path) -> AsyncGenerator[_Cluster]:
    origins = _origins()
    fixtures = build_frozen_chat_peers(tmp_path.resolve(), origins)
    euid = tmp_path.stat().st_uid
    async with AsyncExitStack() as stack, httpx.AsyncClient(trust_env=False) as probe:
        readers = {}
        browsers = {}
        for node, fixture in fixtures.items():
            readers[node] = await stack.enter_async_context(
                serve_fixture(fixture.home, "peer.log", partial(_start, fixture, origins[node]))
            )
            browsers[node] = await _browser(stack, fixture, euid)
        _ = await asyncio.gather(
            *(
                get_when(probe, origin, lambda r: r.status_code == 404)
                for origin in origins.values()
            )
        )
        yield fixtures, readers, browsers, origins


def _timeline(fixture: FrozenPeerFixture) -> str:
    return (
        f"{_DIRECTORY}/{fixture.alias}/timeline"
        f"?order=desc&manifest_sha256={fixture.manifest_sha256}"
    )


async def test_four_gateways_route_all_owners_without_sharing_local_pages(
    cluster: _Cluster,
) -> None:
    fixtures, _readers, browsers, _origins = cluster
    catalogs = [await browser.get(_DIRECTORY) for browser in browsers.values()]
    assert all(row.status_code == 200 and row.content == catalogs[0].content for row in catalogs)
    for node, browser in browsers.items():
        assert (await browser.post(FROZEN_CHAT_PEER_PATH, content=b"{}")).status_code == 404
        for owner, fixture in fixtures.items():
            row = await browser.get(_timeline(fixture))
            assert row.status_code == 200 and row.headers["cache-control"] == "no-store"
            assert _TIMELINE.validate_json(row.content)["entries"] == [
                {"content": f"Synthetic page for {owner}"}
            ]
            assert (fixture.shard / fixture.agent).is_dir()
            assert (fixtures[node].shard / fixture.agent).is_dir() == (node == owner)


async def test_peer_outage_affects_only_that_remote_owner(cluster: _Cluster) -> None:
    fixtures, readers, browsers, _origins = cluster
    stopped = OWNERS[-1]
    readers[stopped].terminate()
    _ = await readers[stopped].wait()
    for node, browser in browsers.items():
        assert (await browser.get(_DIRECTORY)).status_code == 200
        for owner, fixture in fixtures.items():
            result = await browser.get(_timeline(fixture))
            assert result.status_code == (503 if owner == stopped and node != stopped else 200)


def _packet(
    sender: FrozenPeerFixture,
    target: FrozenPeerFixture,
    *,
    audience: str,
    cut: str,
    manifest: str | None = None,
) -> bytes:
    message = canonical_json(
        {
            "domain": "meiva.frozen-chat-peer-request.v1",
            "cluster": CLUSTER,
            "membership_version": 1,
            "membership_sha256": sender.membership_sha256,
            "archive_sha256": cut,
            "manifest_sha256": sender.manifest_sha256 if manifest is None else manifest,
            "sender": sender.home.name,
            "audience": audience,
            "agent": target.agent,
            "alias": target.alias,
            "page": 0,
            "nonce": "d" * 64,
        }
    )
    return canonical_json(
        {"payload": message.decode("ascii"), "signature": sender.signer.sign(message).hex()}
    )


async def test_owner_rejects_bearer_wrong_cut_and_signed_unowned_page(cluster: _Cluster) -> None:
    fixtures, _readers, _browsers, origins = cluster
    sender, owner, other = OWNERS[:3]
    path = origins[owner] + FROZEN_CHAT_PEER_PATH
    own, foreign = fixtures[owner], fixtures[other]
    async with httpx.AsyncClient(trust_env=False) as client:
        bearer_only = await client.post(path, content=b"{}", headers=_AUTH)
        assert bearer_only.status_code == 403
        wrong_cut = await client.post(
            path, content=_packet(fixtures[sender], own, audience=owner, cut="a" * 64)
        )
        assert wrong_cut.status_code == 403
        wrong_manifest = await client.post(
            path,
            content=_packet(fixtures[sender], own, audience=owner, cut=ARCHIVE, manifest="f" * 64),
        )
        assert wrong_manifest.status_code == 403
        unowned = await client.post(
            path, content=_packet(fixtures[sender], foreign, audience=owner, cut=ARCHIVE)
        )
        assert unowned.status_code == 404
        valid = await client.post(
            path, content=_packet(fixtures[sender], own, audience=owner, cut=ARCHIVE)
        )
        assert valid.status_code == 200


@pytest.mark.parametrize("endpoint", ("https://peer.example", "http://192.0.2.1"))
def test_peer_profile_requires_literal_ip_and_remote_tls(tmp_path: Path, endpoint: str) -> None:
    origins = _origins()
    origins[OWNERS[0]] = endpoint
    fixtures = build_frozen_chat_peers(tmp_path.resolve(), origins)
    with pytest.raises(FrozenChatEvidenceError, match="profile is unavailable"):
        _ = _relay(fixtures[OWNERS[1]], tmp_path.stat().st_uid)


async def test_signed_sender_must_match_the_connection_ip(tmp_path: Path) -> None:
    origins = _origins()
    sender, owner = OWNERS[:2]
    origins[sender] = "https://192.0.2.1"
    fixtures = build_frozen_chat_peers(tmp_path.resolve(), origins)
    target = fixtures[owner]
    origin = origins[owner]
    async with (
        serve_fixture(target.home, "peer.log", partial(_start, target, origin)),
        httpx.AsyncClient(trust_env=False) as probe,
    ):
        _ = await get_when(probe, origin, lambda r: r.status_code == 404)
        result = await probe.post(
            origin + FROZEN_CHAT_PEER_PATH,
            content=_packet(fixtures[sender], target, audience=owner, cut=ARCHIVE),
            headers={"X-Forwarded-For": "192.0.2.1"},
        )
        assert result.status_code == 403
    assert FROZEN_CHAT_PEER_PATH not in (target.home / "peer.log").read_text()
