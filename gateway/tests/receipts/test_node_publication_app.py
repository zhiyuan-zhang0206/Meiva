import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from shutil import copy2
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from base.agents.to_user.delivery.read_state import read_state
from base.agents.to_user.delivery.sqlite_store import append_publication_content
from base.api_contracts.user_delivery import MarkPublicationUnread, UserDeliveryMode
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.publication_feed import PublicationFeedGrant
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_link,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, MembershipDocument
from base.cluster.authority.peer_contract.wire import decode_user_origin_request
from base.daemon.health import RouteHandler
from base.daemon.http_transport import start_daemon_http
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from base.host.net.tests.local_http import closed_port_url
from gateway.agents.to_user.node_publication_feed import (
    AuthorizedFeedDisplay,
    node_publication_feed_reader,
)
from gateway.agents.to_user.node_read_delivery import (
    ReadStateDeliveryPage,
    deliver_publication_read_page,
)
from gateway.agents.to_user.node_read_entry import node_publication_read_writer
from gateway.agents.to_user.node_read_peer_http import (
    PUBLICATION_READ_PEER_PATH,
    PublicationReadPeerExchange,
    publication_read_peer_route,
)
from gateway.agents.to_user.publications import (
    NodePublicationFeedReader,
    UserMessageFeed,
)
from gateway.agents.to_user.read_state_origin import sign_publication_read_state
from gateway.app import create_app
from gateway.http.auth.request_principal import AuthPrincipal
from gateway.http.model_catalog import CatalogLoadFailure
from gateway.tests.auth.gateway_auth import gateway_credentials
from gateway.tests.auth.gateway_config import gateway_test_config, gateway_test_process
from services.agent_runner.agent_host.invocation.owner_boot import OwnerLocalBoot
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.lifecycle.instance import take_instance_lock

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)


_PATH = "/api/keyed/v1/agents/{agent_id}/user-messages/read-state"


class _Wake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"publishing read state must not wake {agent}")


@contextmanager
def _node(
    home: Path, name: str, genesis: MembershipDocument, *, reopen: bool = False
) -> Generator[OwnerLocalWrites]:
    if reopen:
        assert (home / "state/node.db").is_file()
    else:
        home.mkdir()
    writers: list[OwnerLocalWrites] = []

    def bind_routes(writer: OwnerLocalWrites) -> dict[tuple[str, str], RouteHandler]:
        writers.append(writer)
        return {}

    boot = OwnerLocalBoot(
        membership=MembershipLog(
            CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
        ),
        timeout_s=1,
        admit_inbound=lambda _principal, _target: False,
        waker=_Wake(),
        bind_routes=bind_routes,
    )
    lock = take_instance_lock(home)
    try:
        _ = boot.mount(lock, local_node=name, darwin=False)
        (writer,) = writers
        writer.append_membership(genesis)
        yield writer
    finally:
        lock.close()


@contextmanager
def _ingress_app(
    home: Path, writes: OwnerLocalWrites, *, feed: NodePublicationFeedReader | None = None
) -> Generator[tuple[FastAPI, TestClient]]:
    config = gateway_test_config()
    with gateway_test_process(home=home) as process:
        app = create_app(
            config,
            process=process,
            process_ownership="borrowed",
            catalog=CatalogLoadFailure(RuntimeError("this fixture serves read state only")),
            publication_read_writer=node_publication_read_writer(
                writes=writes, signer=KEYS["mini"].sign
            ),
            publication_feed_reader=feed,
        )
        yield (
            app,
            TestClient(
                app,
                headers={
                    **gateway_credentials(config),
                    "Idempotency-Scope": "principal-v1",
                },
            ),
        )


def _revision(home: Path, agent: UUID) -> int | None:
    database = home / "state/agents" / str(agent) / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        return read_state(conn).manual_unread_revision


def _activate_remote_target(ingress: OwnerLocalWrites, owner: OwnerLocalWrites) -> None:
    origin = signed_link(
        index=0,
        owner="air",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT,
    )
    (ingress.node.agent_state_dir / str(OTHER_AGENT)).mkdir()
    (owner.node.agent_state_dir / str(OTHER_AGENT)).mkdir()
    ingress.observe(OTHER_AGENT, (origin,))
    owner.activate(OTHER_AGENT, (origin,))


def _assert_local_read_state(
    app: FastAPI, client: TestClient, mini: Path, ingress: OwnerLocalWrites
) -> None:
    paths = app.openapi()["paths"]
    assert "post" in paths[_PATH]
    assert _PATH.replace("read-state", "seen") not in paths
    assert client.get(f"/api/agents/{AGENT}/user-messages").status_code == 503
    local = client.post(
        _PATH.format(agent_id=AGENT),
        json={"action": "mark"},
        headers={"Idempotency-Key": "mark-local"},
    )
    assert local.status_code == 200, local.text
    assert local.json() == {
        "state": "applied",
        "seen_id": 0,
        "manual_unread_revision": "1",
    }
    replay = client.post(
        _PATH.format(agent_id=AGENT),
        json={"action": "mark"},
        headers={"Idempotency-Key": "mark-local"},
    )
    assert replay.status_code == 200 and replay.json() == local.json()
    conflict = client.post(
        _PATH.format(agent_id=AGENT),
        json={"action": "clear", "observed_revision": "1"},
        headers={"Idempotency-Key": "mark-local"},
    )
    assert conflict.status_code == 409, conflict.text
    assert _revision(mini, AGENT) == 1
    assert ingress.pending_publication_read_state(limit=5) == []


def _assert_reopened_remote_queue(
    ingress: OwnerLocalWrites, owner: OwnerLocalWrites, air: Path
) -> None:
    (pending,) = ingress.pending_publication_read_state(limit=5)
    assert pending.receipt.target_agent == OTHER_AGENT
    assert pending.receipt.operation_key == "mark-remote"
    assert pending.principal == "cluster:administrator"
    assert pending.body == b'{"action":"mark"}'

    command = MarkPublicationUnread(action="mark")
    trust, placement, _ = ingress.read_route_snapshot(OTHER_AGENT)
    request, body = sign_publication_read_state(
        OTHER_AGENT,
        AuthPrincipal("cluster", "administrator"),
        pending.receipt.operation_key,
        command,
        trust=trust,
        ingress_node="mini",
        audience_node="air",
        routed_generation=placement.generation,
        signer=KEYS["mini"].sign,
    )
    assert body == pending.body
    decoded = decode_user_origin_request(request.signing_bytes(), request.signature)
    for _ in range(2):
        result = owner.update_publication_read_state(
            OTHER_AGENT, decoded, body, action=decoded.action
        )
        assert result.manual_unread_revision == 1
    assert _revision(air, OTHER_AGENT) == 1
    assert ingress.pending_publication_read_state(limit=5) == [pending]


def _assert_settled_queue_reopens(
    mini: Path, air: Path, genesis: MembershipDocument, accepted: object
) -> None:
    with (
        _node(mini, "mini", genesis, reopen=True) as ingress,
        _node(air, "air", genesis, reopen=True),
    ):
        assert ingress.pending_publication_read_state(limit=5) == []
        assert _revision(air, OTHER_AGENT) == 1
        with _ingress_app(mini, ingress) as (_, client):
            replay = client.post(
                _PATH.format(agent_id=OTHER_AGENT),
                json={"action": "mark"},
                headers={"Idempotency-Key": "peer-mark"},
            )
        assert replay.json() == accepted
        assert ingress.pending_publication_read_state(limit=5) == []


def test_normal_app_commits_locally_and_queues_remotely(tmp_path: Path) -> None:
    genesis = signed_membership(user_read_state_ingress=frozenset({"mini"}))
    mini, air = tmp_path / "mini", tmp_path / "air"
    with _node(mini, "mini", genesis) as ingress, _node(air, "air", genesis) as owner:
        (ingress.node.agent_state_dir / str(AGENT)).mkdir()
        ingress.activate(AGENT, (signed_origin("mini"),))
        _activate_remote_target(ingress, owner)
        with _ingress_app(mini, ingress) as (app, client):
            _assert_local_read_state(app, client, mini, ingress)

            for _ in range(2):
                queued = client.post(
                    _PATH.format(agent_id=OTHER_AGENT),
                    json={"action": "mark"},
                    headers={"Idempotency-Key": "mark-remote"},
                )
                assert queued.status_code == 202, queued.text
                assert queued.json() == {"state": "queued", "operation_key": "mark-remote"}
            assert _revision(air, OTHER_AGENT) is None

    with (
        _node(mini, "mini", genesis, reopen=True) as ingress,
        _node(air, "air", genesis, reopen=True) as owner,
    ):
        assert _revision(mini, AGENT) == 1
        _assert_reopened_remote_queue(ingress, owner, air)


@pytest.mark.asyncio
async def test_http_peer_commits_then_settles_after_replay(tmp_path: Path) -> None:
    genesis = signed_membership(user_read_state_ingress=frozenset({"mini"}))
    mini, air = tmp_path / "mini", tmp_path / "air"
    with _node(mini, "mini", genesis) as ingress, _node(air, "air", genesis) as owner:
        _activate_remote_target(ingress, owner)
        with _ingress_app(mini, ingress) as (_, client):
            queued = client.post(
                _PATH.format(agent_id=OTHER_AGENT),
                json={"action": "mark"},
                headers={"Idempotency-Key": "peer-mark"},
            )
        assert queued.status_code == 202, queued.text
        (pending,) = ingress.pending_publication_read_state(limit=5)
        receive = publication_read_peer_route(owner, KEYS["air"].sign)
        committed_responses = 0

        async def lose_first_ack(raw: bytes) -> tuple[int, bytes, str]:
            nonlocal committed_responses
            answer = await receive(raw)
            if answer[0] != 200:
                return answer
            assert _revision(air, OTHER_AGENT) == 1
            assert ingress.pending_publication_read_state(limit=5) == [pending]
            committed_responses += 1
            return (503, b"", "text/plain") if committed_responses == 1 else answer

        async with httpx.AsyncClient(timeout=2, trust_env=False) as http:
            endpoint = httpx.URL(closed_port_url())

            def resolve(node: str) -> httpx.URL:
                assert node == "air"
                return endpoint

            exchange = PublicationReadPeerExchange(http, resolve, max_reply_bytes=4096)

            async def deliver() -> ReadStateDeliveryPage:
                return await deliver_publication_read_page(
                    ingress, signer=KEYS["mini"].sign, exchange=exchange, after_id=0, limit=5
                )

            unreachable = await deliver()
            assert (unreachable.scanned, unreachable.settled) == (1, 0)
            assert _revision(air, OTHER_AGENT) is None
            assert ingress.pending_publication_read_state(limit=5) == [pending]

            server = await start_daemon_http(
                host="127.0.0.1",
                port=0,
                health_response=lambda: (200, b"{}"),
                extra_routes={("POST", PUBLICATION_READ_PEER_PATH): lose_first_ack},
            )
            async with server:
                _, port = server.sockets[0].getsockname()[:2]
                endpoint = httpx.URL(f"http://127.0.0.1:{port}")
                lost = await deliver()
                assert (lost.scanned, lost.settled) == (1, 0)
                assert _revision(air, OTHER_AGENT) == 1
                assert ingress.pending_publication_read_state(limit=5) == [pending]
                recovered = await deliver()
                assert (recovered.scanned, recovered.settled) == (1, 1)
                assert committed_responses == 2
                assert ingress.pending_publication_read_state(limit=5) == []
                assert (await deliver()).scanned == 0

    _assert_settled_queue_reopens(mini, air, genesis, queued.json())


@pytest.mark.asyncio
async def test_preexisting_ingress_intent_survives_move_to_local_owner(tmp_path: Path) -> None:
    genesis = signed_membership(user_read_state_ingress=frozenset({"mini"}))
    mini, air = tmp_path / "mini", tmp_path / "air"
    with _node(mini, "mini", genesis) as ingress, _node(air, "air", genesis) as owner:
        _activate_remote_target(ingress, owner)
        target = _PATH.format(agent_id=OTHER_AGENT)
        key = {"Idempotency-Key": "accepted-before-handoff"}
        with _ingress_app(mini, ingress) as (_, client):
            accepted = client.post(target, json={"action": "mark"}, headers=key)
            assert accepted.status_code == 202, accepted.text
            (pending,) = ingress.pending_publication_read_state(limit=5)

            _, _, (origin,) = owner.read_route_snapshot(OTHER_AGENT)
            owner.freeze_for_transfer(OTHER_AGENT)
            handoff = signed_link(
                index=1,
                owner="mini",
                kind=LinkKind.HANDOFF,
                previous=origin,
                signer="air",
                agent=OTHER_AGENT,
            )
            moved = (origin, handoff)
            owner.observe(OTHER_AGENT, moved)
            ingress.activate(OTHER_AGENT, moved)
            assert ingress.read_route_snapshot(OTHER_AGENT)[1].generation == 1

            conflict = client.post(
                target, json={"action": "clear", "observed_revision": "1"}, headers=key
            )
            assert conflict.status_code == 409, conflict.text
            retry = client.post(target, json={"action": "mark"}, headers=key)
            assert retry.status_code == 202 and retry.json() == accepted.json()
            assert _revision(mini, OTHER_AGENT) is None
            assert ingress.pending_publication_read_state(limit=5) == [pending]

        peer = await start_daemon_http(
            host="127.0.0.1",
            port=0,
            health_response=lambda: (200, b"{}"),
            extra_routes={
                ("POST", PUBLICATION_READ_PEER_PATH): publication_read_peer_route(
                    ingress, KEYS["mini"].sign
                )
            },
        )
        async with peer, httpx.AsyncClient(timeout=2, trust_env=False) as http:
            _, port = peer.sockets[0].getsockname()[:2]

            def endpoint_for(node: str) -> httpx.URL:
                assert node == "mini"
                return httpx.URL(f"http://127.0.0.1:{port}")

            exchange = PublicationReadPeerExchange(http, endpoint_for, max_reply_bytes=4096)
            delivered = await deliver_publication_read_page(
                ingress, signer=KEYS["mini"].sign, exchange=exchange, after_id=0, limit=5
            )
            assert (delivered.scanned, delivered.settled) == (1, 1)
        assert ingress.pending_publication_read_state(limit=5) == []
        assert _revision(mini, OTHER_AGENT) == 1
        with _ingress_app(mini, ingress) as (_, client):
            replay = client.post(target, json={"action": "mark"}, headers=key)
            assert replay.status_code == 200, replay.text
            assert replay.json() == {
                "state": "applied",
                "seen_id": 0,
                "manual_unread_revision": "1",
            }
        assert ingress.pending_publication_read_state(limit=5) == []
        assert _revision(mini, OTHER_AGENT) == 1


def test_preexisting_local_intent_survives_move_to_remote_owner(tmp_path: Path) -> None:
    genesis = signed_membership(user_read_state_ingress=frozenset({"mini"}))
    mini, air = tmp_path / "mini", tmp_path / "air"
    with _node(mini, "mini", genesis) as ingress, _node(air, "air", genesis) as owner:
        origin = signed_origin("mini")
        local_dir = ingress.node.agent_state_dir / str(AGENT)
        local_dir.mkdir()
        ingress.activate(AGENT, (origin,))
        target = _PATH.format(agent_id=AGENT)
        key = {"Idempotency-Key": "applied-before-handoff"}
        with _ingress_app(mini, ingress) as (_, client):
            applied = client.post(target, json={"action": "mark"}, headers=key)
            assert applied.status_code == 200, applied.text
            assert applied.json()["manual_unread_revision"] == "1"
            assert ingress.pending_publication_read_state(limit=5) == []

            ingress.freeze_for_transfer(AGENT)
            remote_dir = owner.node.agent_state_dir / str(AGENT)
            remote_dir.mkdir()
            _ = copy2(local_dir / "agent.db", remote_dir / "agent.db")
            handoff = signed_link(
                index=1,
                owner="air",
                kind=LinkKind.HANDOFF,
                previous=origin,
                signer="mini",
            )
            moved = (origin, handoff)
            ingress.observe(AGENT, moved)
            owner.activate(AGENT, moved)
            assert _revision(air, AGENT) == 1

            conflict = client.post(
                target, json={"action": "clear", "observed_revision": "1"}, headers=key
            )
            assert conflict.status_code == 409, conflict.text
            retry = client.post(target, json={"action": "mark"}, headers=key)
            assert retry.status_code == 202, retry.text
            assert retry.json() == {"state": "queued", "operation_key": key["Idempotency-Key"]}
            assert ingress.pending_publication_read_state(limit=5) == []
            assert _revision(air, AGENT) == 1


def test_normal_app_reads_the_owner_delivery_id_used_for_seen(tmp_path: Path) -> None:
    genesis = signed_membership(user_read_state_ingress=frozenset({"mini"}))
    home = tmp_path / "mini"
    with _node(home, "mini", genesis) as owner, _node(tmp_path / "air", "air", genesis) as remote:
        _activate_remote_target(owner, remote)
        agent_dir = owner.node.agent_state_dir / str(AGENT)
        agent_dir.mkdir()
        owner.activate(AGENT, (signed_origin("mini"),))
        database = agent_dir / "agent.db"
        with write_transaction(database, darwin=False, timeout_s=1) as conn:
            publication = append_publication_content(
                conn,
                "fixture-publication",
                "Fixture text",
                mode="sdk",
                created_at=datetime(2026, 12, 12, tzinfo=UTC),
            )

        revision = verify_document(genesis).revision
        grant = PublicationFeedGrant(CLUSTER, "mini", revision.version, revision.digest, b"")
        grant = replace(grant, signature=KEYS["operator"].sign(grant.signing_bytes()))
        signed_requests: list[bytes] = []

        def sign(payload: bytes) -> bytes:
            signed_requests.append(payload)
            return KEYS["mini"].sign(payload)

        def authorize(target: UUID, principal: AuthPrincipal) -> AuthorizedFeedDisplay:
            assert principal == AuthPrincipal("cluster", "administrator")
            if target not in {AGENT, OTHER_AGENT}:
                raise PermissionError("fixture only grants the two placed agents")
            return AuthorizedFeedDisplay(1 if target == AGENT else 2, UserDeliveryMode.SDK)

        read_feed = node_publication_feed_reader(
            writes=owner, authorize_target=authorize, grant=grant, signer=sign
        )
        path = f"/api/agents/{AGENT}/user-messages"
        with _ingress_app(home, owner, feed=read_feed) as (_, client):
            unauthorized = UUID(int=OTHER_AGENT.int + 1)
            assert client.get(f"/api/agents/{unauthorized}/user-messages").status_code == 403
            assert client.get(f"/api/agents/{OTHER_AGENT}/user-messages").status_code == 503
            assert client.get("/api/agents/1/user-messages").status_code == 404
            assert signed_requests == []

            feed = UserMessageFeed.model_validate(client.get(path).json())
            assert [(item.id, item.content, item.seen) for item in feed.items] == [
                (publication.id, "Fixture text", False)
            ]
            assert len(signed_requests) == 1
            seen = client.post(
                _PATH.format(agent_id=AGENT),
                json={"action": "advance_seen", "up_to_id": feed.items[0].id},
                headers={"Idempotency-Key": "fixture-seen"},
            )
            assert seen.status_code == 200, seen.text
            pending = UserMessageFeed.model_validate(client.get(path + "?pending=true").json())
            assert (pending.seen_id, pending.items) == (publication.id, [])
            assert len(signed_requests) == 2
