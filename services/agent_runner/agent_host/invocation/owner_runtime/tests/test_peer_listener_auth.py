import asyncio
import hashlib
import json
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import NodeKey
from base.native_process.loaded_commit import LoadedCommit
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    ManagedChatPermit,
    NodeConfig,
    PeerConfig,
)
from services.agent_runner.agent_host.invocation.owner_runtime.peer.listener import (
    PeerRoute,
    serve_peer_listener,
)

_TOKEN = "cluster-bearer-token-fixture-0123456789abcdef"  # noqa: S105


async def _ok(_body: bytes) -> tuple[int, bytes, str]:
    return (200, b'{"ok":true}', "application/json")


async def _wait_ready(client: httpx.AsyncClient, port: int) -> None:
    for _ in range(100):
        try:
            response = await client.get(f"http://127.0.0.1:{port}/healthz")
        except httpx.RequestError:
            await asyncio.sleep(0.02)
            continue
        if response.status_code == 200:
            return
    pytest.fail("peer listener did not become ready")


@pytest.mark.parametrize("require_auth", [False, True])
async def test_peer_listener_optional_cluster_bearer_auth(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
    require_auth: bool,
) -> None:
    port = unused_tcp_port_factory()
    key = tmp_path / "node-key"
    _ = key.write_text(KEYS["mini"].private_bytes_raw().hex())
    key.chmod(0o600)
    token_file = tmp_path / "cluster-token"
    _ = token_file.write_text(_TOKEN)
    token_file.chmod(0o600)
    peer = PeerConfig(
        port=port,
        node_key_file=key,
        cluster_token_file=token_file if require_auth else None,
        endpoints={},
    )
    stop = asyncio.Event()
    digest = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest() if require_auth else None
    task = asyncio.create_task(
        serve_peer_listener(
            peer,
            tmp_path,
            LoadedCommit(source_root=tmp_path, sha="a" * 40),
            stop,
            (PeerRoute("/peer/ping", _ok, 1024),),
            poll_s=0.05,
            cluster_token_digest=digest,
        )
    )
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            await _wait_ready(client, port)
            unauth = await client.post(f"http://127.0.0.1:{port}/peer/ping", content=b"{}")
            if require_auth:
                assert unauth.status_code == 401
                wrong = await client.post(
                    f"http://127.0.0.1:{port}/peer/ping",
                    headers={"Authorization": "Bearer wrong-token-0123456789abcdef0123456789"},
                    content=b"{}",
                )
                assert wrong.status_code == 401
                authed = await client.post(
                    f"http://127.0.0.1:{port}/peer/ping",
                    headers={"Authorization": f"Bearer {_TOKEN}"},
                    content=b"{}",
                )
                assert authed.status_code == 200
            else:
                assert unauth.status_code == 200
    finally:
        stop.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)


def test_node_config_ignores_legacy_cluster_read_and_relaxes_permit_expiry(tmp_path: Path) -> None:
    membership = signed_membership(nodes=(NodeKey("mini", public_key(KEYS["mini"])),))
    profile = {
        "node": "mini",
        "cluster": CLUSTER,
        "operator_key": public_key(KEYS["operator"]).hex(),
        "genesis_digest": verify_document(membership).revision.digest,
        "membership": [
            {
                "payload": membership.signing_bytes().decode(),
                "signature": membership.signature.hex(),
            }
        ],
        "agents": [],
        "port": 18281,
        "local_token_file": str(tmp_path / "node-token"),
        "cluster_read": {
            "expected_nodes": ["mini", "air"],
            "machine_paused": False,
            "machine_readers": {"51": ["agents"]},
        },
    }
    config = NodeConfig.model_validate_json(json.dumps(profile))
    assert config.node == "mini"
    assert config.operator_peer_grants == []
    assert config.chat_birth_permit is None

    past = datetime(2020, 1, 1, tzinfo=UTC)
    expired_permit = ManagedChatPermit(
        domain="meiva.managed-chat-birth-permit.v1",
        cluster=CLUSTER,
        genesis_digest=config.genesis_digest,
        node="mini",
        node_public_key=public_key(KEYS["mini"]).hex(),
        deployment="1" * 40,
        profile_sha256="2" * 64,
        generation=0,
        kind=LinkKind.BIRTH,
        not_before=past + timedelta(days=1),
        expires_at=past,
        actions=("submit",),
        sdk_parents=(AGENT,),
    )
    assert expired_permit.node == "mini"
    timeless_permit = ManagedChatPermit(
        domain="meiva.managed-chat-birth-permit.v1",
        cluster=CLUSTER,
        genesis_digest=config.genesis_digest,
        node="mini",
        node_public_key=public_key(KEYS["mini"]).hex(),
        deployment="1" * 40,
        profile_sha256="2" * 64,
        generation=0,
        kind=LinkKind.BIRTH,
        actions=("submit",),
    )
    assert timeless_permit.not_before is None and timeless_permit.expires_at is None
