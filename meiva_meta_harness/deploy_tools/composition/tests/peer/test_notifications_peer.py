from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.ask import AnswerQuestions, AskBatch, AskQuestion
from base.api_contracts.conversation.live_chat import AdvanceChatSeen, LiveOperations, LiveUserAgent
from base.api_contracts.harness.values import QuestionType, TextQuestion
from base.daemon.health import start_health_server, stop_health_server
from base.native_process.loaded_commit import LoadedCommit
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.notifications.snapshot import (
    HostNotifications,
    merge_snapshots,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import (
    LocalRoutes,
    local_user_routes,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import fixed_now
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    write_chat_view,
)
from meiva_meta_harness.browser_http.app import create_browser_app
from meiva_meta_harness.browser_http.notification_wire import (
    Notification,
    NotificationSnapshot,
    question_tag,
    unread_tag,
)
from meiva_meta_harness.browser_http.server import local_route_caller
from meiva_meta_harness.domain.inbox.host_write import OperationKey, OriginPrincipal
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import append_inline_publication
from meiva_meta_harness.domain.to_user.delivery.timeline_row import latest_publication_seq
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.runtime import (
    PeerWorker,
    serve_peer_worker,
    start_peer_worker,
)
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.fleet.user.user_wire import (
    MAX_USER_REPLY,
    MAX_USER_REQUEST,
    USER_NOTIFICATIONS_PATH,
    PeerNotificationsReply,
    PeerNotificationsRequest,
)
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import SNAPSHOT_TIMEOUT_S

_USER = OriginPrincipal("user:fixture")
_ORIGIN = "http://127.0.0.1:8280"
_BEARER = "notification-peer-browser-fixture-bearer"
_TOKEN = "c" * 40
_CLUSTER_NODES = frozenset({"mini", "air"})


@dataclass(frozen=True, slots=True)
class _AgentSpec:
    born_display: bool = True
    label: str | None = None
    alias: int | None = None


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _no_wake_outbox(_source: object) -> None:
    return None


async def _unused_apply(
    _action: object, _agent: UUID, _raw: bytes, _authorize: object
) -> tuple[int, bytes, str]:
    raise AssertionError("notification relay never applies a user action")


async def _unused_activity(
    agent: UUID,
    capabilities: LiveOperations,
    authorize: HostScopeCheck,
    *,
    include_schedules: bool,
    include_workers: bool = False,
) -> LiveUserAgent | None:
    del agent, capabilities, authorize, include_schedules, include_workers
    raise AssertionError("notification relay never reads live activity")


async def _unused_children(*_roots: UUID) -> tuple[()]:
    raise AssertionError("notification relay never reads workers")


class _Host:
    def __init__(
        self,
        home: Path,
        node: str,
        specs: dict[UUID, _AgentSpec],
        endpoints: dict[str, str],
        port: int,
        token: str,
        *,
        deadline: float,
    ) -> None:
        self.home = home.resolve()
        self.node = node
        self.port = port
        self.token = token
        self.deadline = deadline
        self.home.mkdir(parents=True, exist_ok=True)
        self.token_file = self.home / "cluster-token"
        _ = self.token_file.write_text(token)
        self.token_file.chmod(0o600)
        self.agent_dir = self.home / "agents"
        self.agent_dir.mkdir()
        self.active = set(specs)
        self.displays: dict[UUID, bool] = {}
        self.labels: dict[UUID, str | None] = {}
        self.aliases: dict[UUID, int | None] = {}
        node_state = HostLocalNode(
            self.agent_dir,
            self.home / "host.db",
            CLUSTER,
            _CLUSTER_NODES,
            node,
            False,
            2,
            Lock(),
        )
        self.writes = HostLocalWrites(node_state, lambda _principal, _agent: True, _NoWake())
        for agent, spec in specs.items():
            self._activate(agent, spec)
        self.projection = ProjectionReader(self.writes, now=fixed_now)
        self._relay: UserRelay | None = None
        self.peer_gate: asyncio.Event | None = None
        self.endpoints = endpoints
        self.notifications = HostNotifications(
            self.writes,
            lambda: tuple(self.active),
            lambda agent: self.displays.get(agent, True),
            self.labels.get,
            self.aliases.get,
            self.projection,
            remote_snapshots=self._read_remote,
            snapshot_ttl_s=0.0,
        )
        self.worker: PeerWorker | None = None
        self.stop = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    def _activate(self, agent: UUID, spec: _AgentSpec) -> None:
        (self.agent_dir / str(agent)).mkdir()
        self.writes.activate(agent)
        record_local(self.writes.node.host_db, self.writes.node.local_node, agent)
        self.displays[agent] = spec.born_display
        self.labels[agent] = spec.label
        self.aliases[agent] = spec.alias

    @property
    def relay(self) -> UserRelay:
        if self._relay is None:
            raise AssertionError("host relay is not started")
        return self._relay

    async def _read_remote(self) -> tuple[tuple[NotificationSnapshot, ...], tuple[str, ...]]:
        relay = self._relay
        return ((), ()) if relay is None else await relay.peer_notifications()

    async def _local_snapshot_for_peer(self) -> NotificationSnapshot:
        gate = self.peer_gate
        if gate is not None:
            _ = await gate.wait()
        return await self.notifications.local_snapshot()

    async def start(self, stack: AsyncExitStack) -> None:
        peer_config = PeerConfig(
            host="127.0.0.1",
            port=self.port,
            cluster_token_file=self.token_file,
            endpoints=self.endpoints,
        )
        worker = await start_peer_worker(
            stack,
            peer_config,
            self.writes,
            self.home,
            wake_outbox=_no_wake_outbox,
            timeout_s=2.0,
        )
        if worker is None:
            raise AssertionError("peer worker was not created")
        relay = UserRelay(
            HostLocalAPI(
                writes=self.writes,
                apply=_unused_apply,
                local_agents=lambda: tuple(self.active),
                activity=_unused_activity,
                local_children=_unused_children,
                local_notifications=self._local_snapshot_for_peer,
            ),
            exchange=worker.exchange,
            peer_nodes=frozenset(self.endpoints),
        )
        self.worker = worker
        self._relay = relay
        self.task = asyncio.create_task(
            serve_peer_worker(
                worker,
                self.home,
                LoadedCommit(source_root=self.home, sha="a" * 40),
                self.stop,
                poll_s=0.05,
                user=relay,
            )
        )

    async def close(self) -> None:
        self.stop.set()
        task = self.task
        if task is not None:
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5.0)


async def _wait_peer(port: int) -> None:
    async with httpx.AsyncClient(timeout=1.0, trust_env=False) as client:
        for _ in range(100):
            try:
                response = await client.get(f"http://127.0.0.1:{port}/healthz")
            except httpx.RequestError:
                await asyncio.sleep(0.02)
                continue
            if response.status_code == 200:
                return
    pytest.fail("peer listener did not become ready")


@asynccontextmanager
async def _stub_peer(
    tmp_path: Path,
    port: int,
    handler: Callable[[bytes], Awaitable[tuple[int, bytes, str]]],
) -> AsyncGenerator[str, None]:
    home = (tmp_path / f"stub-{port}").resolve()
    home.mkdir(parents=True)
    route = ("POST", USER_NOTIFICATIONS_PATH)
    server = await start_health_server(
        "host_peer",
        port,
        home=home,
        extra_routes={route: handler},
        body_limits={route: MAX_USER_REQUEST},
        auth_digests=frozenset({hashlib.sha256(_TOKEN.encode()).hexdigest()}),
        image=LoadedCommit(source_root=home, sha="a" * 40),
    )
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await stop_health_server(server)


@asynccontextmanager
async def _two_hosts(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
    *,
    air_agents: dict[UUID, _AgentSpec],
    mini_agents: dict[UUID, _AgentSpec],
    deadline: float = 0.2,
) -> AsyncGenerator[tuple[_Host, _Host], None]:
    air_port = unused_tcp_port_factory()
    mini_port = unused_tcp_port_factory()
    endpoints = {
        "air": f"http://127.0.0.1:{air_port}",
        "mini": f"http://127.0.0.1:{mini_port}",
    }
    async with AsyncExitStack() as stack:
        air = _Host(
            tmp_path / "air",
            "air",
            air_agents,
            endpoints,
            air_port,
            _TOKEN,
            deadline=deadline,
        )
        mini = _Host(
            tmp_path / "mini",
            "mini",
            mini_agents,
            endpoints,
            mini_port,
            _TOKEN,
            deadline=deadline,
        )
        await air.start(stack)
        await mini.start(stack)
        try:
            await _wait_peer(air_port)
            await _wait_peer(mini_port)
            yield air, mini
        finally:
            await air.close()
            await mini.close()


class _NoDelivery:
    def running_turn_id(self, agent: UUID) -> str | None:
        del agent
        return None

    def queue_compact(self, agent: UUID, operation_key: str) -> None:
        del agent, operation_key
        raise AssertionError("This route fixture does not compact")

    def request_cancel(
        self, agent: UUID, *, turn_id: str, authorize: HostScopeCheck | None = None
    ) -> bool:
        del agent, turn_id, authorize
        raise AssertionError("notification routes do not cancel turns")

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        del agent, inbox_id, authorize
        raise AssertionError("notification routes do not read replies")


def _entry_routes(host: _Host) -> LocalRoutes:
    return LocalRoutes(
        host.writes,
        _NoDelivery(),
        dict.fromkeys(host.active, Harness.MEIVA),
        _USER,
        projection=host.projection,
        notifications=host.notifications,
    )


@asynccontextmanager
async def _entry_browser(host: _Host) -> AsyncGenerator[httpx.AsyncClient, None]:
    handlers = local_user_routes(_entry_routes(host), None, host.relay)
    app = create_browser_app(
        local_route_caller(handlers),
        gateway_token_digest=hashlib.sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 100.0,
        wall_clock=fixed_now().timestamp,
        mint_session=lambda: "s" * 43,
        browser_origins=(_ORIGIN,),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_ORIGIN
    ) as client:
        login = await client.post(
            "/api/auth/login",
            headers={
                "X-Meiva-Browser-Origin": _ORIGIN,
                "Origin": _ORIGIN,
                "Authorization": f"Bearer {_BEARER}",
            },
        )
        assert login.status_code == 200
        cookie = login.headers["set-cookie"].split(";", 1)[0]
        client.headers["Cookie"] = cookie
        client.headers["X-Meiva-Browser-Origin"] = _ORIGIN
        yield client


async def _browser_snapshot(client: httpx.AsyncClient) -> NotificationSnapshot:
    response = await client.get("/api/notifications")
    assert response.status_code == 200
    return NotificationSnapshot.model_validate_json(response.content)


def _publish_inline(host: _Host, agent: UUID, content: str, key: str) -> None:
    with host.writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = append_inline_publication(conn, key, content, created_at=fixed_now())


def _ask_question(host: _Host, agent: UUID, title: str, key: str) -> int:
    result = HostQuestions(host.writes, fixed_now).ask(
        agent,
        AskBatch(
            questions=[AskQuestion(title=title, question=TextQuestion(type=QuestionType.TEXT))]
        ),
        OperationKey(key),
        lambda _conn: None,
    )
    return result.ids[0]


def _advance_seen(host: _Host, agent: UUID) -> None:
    with host.writes.local_turn_transaction(agent, write=False) as (conn, _):
        latest = latest_publication_seq(conn)
    with host.writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = write_chat_view(
            conn,
            AdvanceChatSeen.model_validate(
                {
                    "action": "advance_chat_seen",
                    "up_to_seq": str(latest),
                }
            ),
            born_displayed=host.displays[agent],
        )


def _answer_question(host: _Host, agent: UUID, question_id: int, key: str) -> None:
    resolved = HostQuestions(host.writes, fixed_now).answer(
        agent,
        AnswerQuestions.model_validate(
            {"expected_ids": [question_id], "results": [{"id": question_id}]}
        ),
        OperationKey(key),
        _USER,
        lambda _state: None,
    )
    assert resolved is not None


def _bare_relay(
    writes: HostLocalWrites,
    exchange: AgentMessagePeerExchange,
    *,
    peer_nodes: frozenset[str],
    deadline: float = 0.2,
    local_notifications: Callable[[], Awaitable[NotificationSnapshot]] | None = None,
) -> UserRelay:
    return UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused_apply,
            local_agents=tuple,
            activity=_unused_activity,
            local_children=_unused_children,
            local_notifications=local_notifications,
        ),
        exchange=exchange,
        peer_nodes=peer_nodes,
    )


def _bare_writes(tmp_path: Path, node: str) -> HostLocalWrites:
    home = (tmp_path / node).resolve()
    home.mkdir(parents=True)
    node_state = HostLocalNode(
        home / "agents",
        home / "host.db",
        CLUSTER,
        _CLUSTER_NODES,
        node,
        False,
        2,
        Lock(),
    )
    (home / "agents").mkdir()
    return HostLocalWrites(node_state, lambda _principal, _agent: True, _NoWake())


async def test_two_real_hosts_merge_remote_unread_and_questions_and_retract(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _two_hosts(
        tmp_path,
        unused_tcp_port_factory,
        air_agents={AGENT: _AgentSpec(label="Local", alias=7)},
        mini_agents={OTHER_AGENT: _AgentSpec(label="Builder", alias=8)},
    ) as (air, mini):
        _publish_inline(air, AGENT, "Local output", "air-1")
        _publish_inline(mini, OTHER_AGENT, "Remote **output**", "mini-1")
        question_id = _ask_question(mini, OTHER_AGENT, "Deploy now?", "mini-ask")
        async with _entry_browser(air) as client:
            snapshot = await _browser_snapshot(client)
            by_tag = {item.tag: item for item in snapshot.notifications}
            assert set(by_tag) == {
                unread_tag(AGENT),
                unread_tag(OTHER_AGENT),
                question_tag(OTHER_AGENT, question_id),
            }
            assert [item.tag for item in snapshot.notifications] == sorted(by_tag)
            assert (
                by_tag[unread_tag(AGENT)].subject,
                by_tag[unread_tag(AGENT)].body,
            ) == ("#7 · Local", "Local output")
            remote_unread = by_tag[unread_tag(OTHER_AGENT)]
            assert (remote_unread.subject, remote_unread.body) == (
                "#8 · Builder",
                "Remote output",
            )
            question = by_tag[question_tag(OTHER_AGENT, question_id)]
            assert (question.subject, question.body) == ("Deploy now?", "#8 · Builder")

            _advance_seen(mini, OTHER_AGENT)
            _answer_question(mini, OTHER_AGENT, question_id, "mini-answer")
            retracted = await _browser_snapshot(client)
            assert [item.tag for item in retracted.notifications] == [unread_tag(AGENT)]


async def test_unreachable_peer_drops_last_snapshot_and_stalls_only_to_its_deadline(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _two_hosts(
        tmp_path,
        unused_tcp_port_factory,
        air_agents={AGENT: _AgentSpec(label="Local", alias=7)},
        mini_agents={OTHER_AGENT: _AgentSpec(label="Builder", alias=8)},
        deadline=0.15,
    ) as (air, mini):
        _publish_inline(mini, OTHER_AGENT, "Remote output", "mini-1")
        async with _entry_browser(air) as client:
            first = await _browser_snapshot(client)
            assert [item.tag for item in first.notifications] == [unread_tag(OTHER_AGENT)]

            gate = asyncio.Event()
            mini.peer_gate = gate
            try:
                started = time.monotonic()
                stalled = await _browser_snapshot(client)
                elapsed = time.monotonic() - started
                assert elapsed < SNAPSHOT_TIMEOUT_S + 1.0  # timing-guard: only catches a hang
                assert stalled.notifications == ()
                assert stalled.unavailable_hosts == ("mini",)

                _advance_seen(mini, OTHER_AGENT)
            finally:
                gate.set()
                mini.peer_gate = None
            cleared = await _browser_snapshot(client)
            assert cleared == NotificationSnapshot(unavailable_hosts=(), notifications=())


async def test_peer_route_authorization_and_route_absence_from_public_listeners(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _two_hosts(
        tmp_path,
        unused_tcp_port_factory,
        air_agents={AGENT: _AgentSpec(label="Local", alias=7)},
        mini_agents={},
    ) as (air, _mini):
        _publish_inline(air, AGENT, "Local output", "air-1")
        url = f"http://127.0.0.1:{air.port}{USER_NOTIFICATIONS_PATH}"
        auth = {"Authorization": f"Bearer {_TOKEN}"}
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            assert (await client.post(url, content=b'{"ingress":"mini"}')).status_code == 401
            assert (
                await client.post(
                    url,
                    headers={"Authorization": "Bearer " + "w" * 40},
                    content=b'{"ingress":"mini"}',
                )
            ).status_code == 401
            for body in (
                b'{"ingress":"air"}',
                b'{"ingress":"other"}',
                b'{"ingress":"mini","focus":"7"}',
                b"{}",
                b"not json",
            ):
                refused = await client.post(url, headers=auth, content=body)
                assert refused.status_code == 403, body
            ok = await client.post(url, headers=auth, content=b'{"ingress":"mini"}')
            assert ok.status_code == 200
            reply = PeerNotificationsReply.model_validate_json(ok.content)
            assert reply.node == "air"
            assert [item.tag for item in reply.notifications] == [unread_tag(AGENT)]
            oversized = await client.post(url, headers=auth, content=b" " * (MAX_USER_REQUEST + 1))
            assert oversized.status_code == 400
            assert "body too large" in PeerErrorReply.model_validate_json(oversized.content).error

        health_port = unused_tcp_port_factory()
        handlers = local_user_routes(_entry_routes(air), None, air.relay)
        local_digest = hashlib.sha256(air.token.encode("ascii")).hexdigest()
        server = await start_health_server(
            "agent_host",
            health_port,
            home=air.home,
            extra_routes=handlers,
            auth_digests=frozenset({local_digest}),
            image=LoadedCommit(source_root=air.home, sha="a" * 40),
        )
        try:
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                response = await client.post(
                    f"http://127.0.0.1:{health_port}{USER_NOTIFICATIONS_PATH}",
                    headers=auth,
                    content=b'{"ingress":"mini"}',
                )
                assert response.status_code == 404
        finally:
            await stop_health_server(server)
        async with _entry_browser(air) as client:
            browser_response = await client.post(
                USER_NOTIFICATIONS_PATH, content=b'{"ingress":"mini"}'
            )
            assert browser_response.status_code in {404, 405}


async def test_peer_notifications_resolve_tag_conflicts_by_node_order(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    writes = _bare_writes(tmp_path, "air")
    seen: list[str] = []

    def handler_for(node: str) -> Callable[[bytes], Awaitable[tuple[int, bytes, str]]]:
        async def handler(raw: bytes) -> tuple[int, bytes, str]:
            assert PeerNotificationsRequest.model_validate_json(raw) == (
                PeerNotificationsRequest(ingress="air")
            )
            seen.append(node)
            notification = Notification(
                tag=unread_tag(AGENT),
                kind="unread",
                agent=AGENT,
                alias=7,
                subject=f"From {node}",
                body="body",
            )
            return (
                200,
                PeerNotificationsReply(node=node, notifications=(notification,)).wire(),
                "application/json",
            )

        return handler

    ports = {"mini": unused_tcp_port_factory(), "laptop-air": unused_tcp_port_factory()}
    async with AsyncExitStack() as stack:
        urls = {
            node: await stack.enter_async_context(_stub_peer(tmp_path, port, handler_for(node)))
            for node, port in ports.items()
        }
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            exchange = AgentMessagePeerExchange(
                client, lambda node: httpx.URL(urls[node]), bearer_token=_TOKEN
            )
            relay = _bare_relay(writes, exchange, peer_nodes=frozenset({"air", "mini", "laptop-air"}))
            read = await relay.peer_notifications()
    assert set(seen) == {"laptop-air", "mini"}
    assert read[1] == ()
    assert [snapshot.notifications[0].subject for snapshot in read[0]] == [
        "From laptop-air",
        "From mini",
    ]
    local = NotificationSnapshot(
        unavailable_hosts=(),
        notifications=(
            Notification(
                tag=unread_tag(AGENT),
                kind="unread",
                agent=AGENT,
                alias=7,
                subject="Local",
                body="body",
            ),
        ),
    )
    with caplog.at_level(logging.WARNING):
        merged = merge_snapshots(local, read[0])
    assert [item.subject for item in merged.notifications] == ["Local"]
    assert any("conflicts across snapshots" in message for message in caplog.messages)
    assert [
        item.subject
        for item in merge_snapshots(
            NotificationSnapshot(unavailable_hosts=(), notifications=()), read[0]
        ).notifications
    ] == ["From laptop-air"]


async def test_peer_notifications_have_no_stale_rows_and_reject_oversized_replies(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    writes = _bare_writes(tmp_path, "air")
    mode = "offline"
    notification = Notification(
        tag=unread_tag(OTHER_AGENT),
        kind="unread",
        agent=OTHER_AGENT,
        alias=8,
        subject="#8",
        body="Remote",
    )

    async def handler(raw: bytes) -> tuple[int, bytes, str]:
        assert PeerNotificationsRequest.model_validate_json(raw) == (
            PeerNotificationsRequest(ingress="air")
        )
        if mode == "offline":
            return (
                503,
                PeerErrorReply(error="peer offline").model_dump_json().encode(),
                "application/json",
            )
        if mode == "oversize":
            return 200, b"x" * (MAX_USER_REPLY + 1), "application/json"
        node = "other" if mode == "wrong-node" else "mini"
        return (
            200,
            PeerNotificationsReply(node=node, notifications=(notification,)).wire(),
            "application/json",
        )

    port = unused_tcp_port_factory()
    async with (
        _stub_peer(tmp_path, port, handler) as url,
        httpx.AsyncClient(timeout=2.0, trust_env=False) as client,
    ):
        exchange = AgentMessagePeerExchange(
            client, lambda _node: httpx.URL(url), bearer_token=_TOKEN
        )
        relay = _bare_relay(writes, exchange, peer_nodes=frozenset({"air", "mini"}))
        never = await relay.peer_notifications()
        assert never == ((), ("mini",))

        mode = "ok"
        assert (await relay.peer_notifications())[1] == ()
        for failure_mode in ("offline", "oversize", "wrong-node"):
            mode = failure_mode
            failed = await relay.peer_notifications()
            assert failed == ((), ("mini",)), failure_mode

        mode = "ok"
        pruned = _bare_relay(
            writes,
            exchange,
            peer_nodes=frozenset({"air", "mini"}),
            deadline=0.1,
        )
        _ = await pruned.peer_notifications()
        replaced = replace(pruned, peer_nodes=frozenset({"air"}))
        pruned_read = await replaced.peer_notifications()
        assert pruned_read == ((), ())


async def test_receive_notifications_refuses_a_reply_over_the_limit(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    writes = _bare_writes(tmp_path, "air")
    notifications = tuple(
        Notification(
            tag=f"{index:06d}",
            kind="unread",
            agent=AGENT,
            alias=None,
            subject="s" * 1024,
            body="b" * 1024,
        )
        for index in range(4000)
    )
    snapshot = NotificationSnapshot.model_construct(notifications=notifications)

    async def local() -> NotificationSnapshot:
        return snapshot

    port = unused_tcp_port_factory()
    async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
        exchange = AgentMessagePeerExchange(client, lambda _node: httpx.URL("http://127.0.0.1"))
        relay = _bare_relay(
            writes,
            exchange,
            peer_nodes=frozenset({"mini"}),
            local_notifications=local,
        )
        async with _stub_peer(tmp_path, port, relay.receive_notifications) as url:
            response = await client.post(
                f"{url}{USER_NOTIFICATIONS_PATH}",
                headers={"Authorization": f"Bearer {_TOKEN}"},
                content=b'{"ingress":"mini"}',
            )
    assert response.status_code == 503
    assert "unavailable" in PeerErrorReply.model_validate_json(response.content).error


async def test_concurrent_snapshots_read_the_peers_independently(tmp_path: Path) -> None:
    writes = _bare_writes(tmp_path, "air")
    calls = 0
    entered = asyncio.Event()
    release = asyncio.Event()
    clock = [100.0]

    async def remote() -> tuple[tuple[NotificationSnapshot, ...], tuple[str, ...]]:
        nonlocal calls
        calls += 1
        entered.set()
        _ = await release.wait()
        return (), ()

    notifications = HostNotifications(
        writes,
        tuple,
        lambda _agent: True,
        lambda _agent: None,
        lambda _agent: None,
        ProjectionReader(writes, now=fixed_now),
        remote_snapshots=remote,
        monotonic=lambda: clock[0],
        snapshot_ttl_s=1.0,
    )
    first = asyncio.create_task(notifications.snapshot())
    _ = await entered.wait()
    second = asyncio.create_task(notifications.snapshot())
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(first, second)
    assert results == [
        NotificationSnapshot(unavailable_hosts=(), notifications=()),
        NotificationSnapshot(unavailable_hosts=(), notifications=()),
    ]
    assert calls == 2
    clock[0] += 2.0
    _ = await notifications.snapshot()
    assert calls == 3


async def test_staggered_clients_and_peer_route_share_one_tick_computation(
    tmp_path: Path,
) -> None:
    writes = _bare_writes(tmp_path, "air")
    clock = [100.0]
    local_calls = 0
    remote_calls = 0

    def local_agents() -> tuple[UUID, ...]:
        nonlocal local_calls
        local_calls += 1
        return (AGENT,)

    async def remote() -> tuple[tuple[NotificationSnapshot, ...], tuple[str, ...]]:
        nonlocal remote_calls
        remote_calls += 1
        return (), ()

    notifications = HostNotifications(
        writes,
        local_agents,
        lambda _agent: True,
        lambda _agent: "Builder",
        lambda _agent: 7,
        ProjectionReader(writes, now=fixed_now),
        remote_snapshots=remote,
        monotonic=lambda: clock[0],
        snapshot_ttl_s=1.0,
    )
    first = await notifications.snapshot()
    assert (local_calls, remote_calls) == (1, 1)
    clock[0] += 0.5
    second = await notifications.snapshot()
    assert second == first
    assert (local_calls, remote_calls) == (1, 2)
    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused_apply,
            local_agents=tuple,
            activity=_unused_activity,
            local_children=_unused_children,
            local_notifications=notifications.local_snapshot,
        ),
        exchange=None,
        peer_nodes=frozenset({"air", "mini"}),
    )
    status, body, _ = await relay.receive_notifications(b'{"ingress":"mini"}')
    assert status == 200
    assert [
        item.tag for item in PeerNotificationsReply.model_validate_json(body).notifications
    ] == []
    assert (local_calls, remote_calls) == (1, 2)
    clock[0] += 0.4
    third = await notifications.snapshot()
    assert third == first
    assert (local_calls, remote_calls) == (1, 3)
    clock[0] += 0.2
    _ = await notifications.snapshot()
    assert (local_calls, remote_calls) == (2, 4)
