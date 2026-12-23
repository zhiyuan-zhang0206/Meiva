import asyncio
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Literal, NamedTuple, NotRequired, TypedDict
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    AgentRoster,
    LiveAgentParent,
    LiveOperations,
    LiveSubagent,
    LiveUserAgent,
    WorkerObservation,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    background,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    HostLocalAPI,
    LocalRosterSnapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.fleet.user.user_wire import USER_ROSTER_PATH
from meiva_meta_harness.host.net.read_snapshot import SNAPSHOT_TIMEOUT_S
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB

_NOW = datetime(2026, 12, 14, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"roster must not wake {agent}")


class _Fleet(NamedTuple):
    air: tuple[UUID, ...]
    laptop: tuple[UUID, ...]
    mini: tuple[UUID, ...]


def _roster_fixture(home: Path) -> tuple[HostLocalWrites, _Fleet]:
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _principal, _agent: False, _NoWake())
    hosted: dict[str, list[UUID]] = {"air": [], "laptop-air": [], "mini": []}
    for i, audience in enumerate(("air",) * 12 + ("laptop-air",) * 8 + ("mini",) * 2):
        agent = UUID(f"0190a000-0000-7000-8000-{i:012x}")
        hosted[audience].append(agent)
        if audience != node.local_node:
            continue
        (home / str(agent)).mkdir()
        writes.activate(agent)
        record_hosted(writes.node.host_db, agent)
    return writes, _Fleet(tuple(hosted["air"]), tuple(hosted["laptop-air"]), tuple(hosted["mini"]))


def _peer_roster(node: str, agents: tuple[UUID, ...]) -> httpx.Response:
    rows = tuple(
        LiveUserAgent(
            agent=agent,
            harness=Harness.MEIVA,
            node=node,
            capabilities=LiveOperations(stop=False),
        )
        for agent in agents
    )
    reply = LocalRosterSnapshot(node=node, agents=rows, parents={}, workers=())
    return httpx.Response(200, stream=httpx.ByteStream(reply.wire()))


async def _unused(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("Roster must not perform a user action")


class _VisibleRow(TypedDict):
    agent: UUID
    subagents: NotRequired[list[LiveSubagent]]
    active_workers_count: NotRequired[int]


class _Roster(TypedDict):
    agents: list[_VisibleRow]
    unavailable_hosts: list[str]


def _worker_observations(parent: UUID) -> tuple[WorkerObservation, ...]:
    worker_ids = [UUID(f"0190b000-0000-7000-8000-{index:012x}") for index in range(5)]
    workers = [
        LiveSubagent(
            agent=worker_id,
            node="mini",
            display_to_user=False,
            harness=Harness.MEIVA,
            status="running" if index == 1 else "idling",
            alias=None,
            label=None,
            model=None,
            last_active_at=None,
            active_shells_count=int(index == 2),
            active_schedules_count=int(index == 3),
            active_workers_count=int(index == 4),
        )
        for index, worker_id in enumerate(worker_ids)
    ]
    return (
        WorkerObservation(parent=parent, worker=workers[0]),
        WorkerObservation(parent=worker_ids[0], worker=workers[1]),
        *(WorkerObservation(parent=parent, worker=worker) for worker in workers[2:]),
    )


async def _peer_response_for_failure(
    request: httpx.Request,
    fleet: _Fleet,
    failure: str,
    blocked: asyncio.Event,
    on_cancel: Callable[[], None],
) -> httpx.Response:
    audience = request.url.host
    assert request.url.path == "/host-local/user-peer-roster"
    agents = fleet.air if audience == "air" else fleet.laptop
    if failure == "healthy" or audience != "air":
        return _peer_roster(audience, agents)
    if failure == "stall":
        try:
            _ = await blocked.wait()
        finally:
            on_cancel()
    if failure == "transport":
        raise httpx.ConnectError("peer offline")
    if failure == "wrong-node":
        return _peer_roster("laptop-air", agents)
    return httpx.Response(int(failure.removeprefix("http-")))


@pytest.mark.parametrize(
    "failure", ["healthy", "stall", "transport", "http-503", "http-404", "wrong-node"]
)
async def test_live_roster_isolates_an_unavailable_host(
    tmp_path: Path,
    failure: Literal["healthy", "stall", "transport", "http-503", "http-404", "wrong-node"],
) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    local = dict.fromkeys(fleet.mini, Harness.MEIVA)
    healthy = list(fleet.laptop)
    activity = UserActivity(
        writes,
        local,
        lambda _agent: None,
        background(),
        {},
        {},
        running_turn_id=lambda _agent: None,
    )
    blocked = asyncio.Event()
    cancelled = 0
    children_calls: list[tuple[UUID, ...]] = []

    def mark_cancelled() -> None:
        nonlocal cancelled
        cancelled += 1

    async def transport(request: httpx.Request) -> httpx.Response:
        return await _peer_response_for_failure(request, fleet, failure, blocked, mark_cancelled)

    async def children(
        *roots: UUID, include_visible: bool = False
    ) -> tuple[WorkerObservation, ...]:
        del include_visible
        children_calls.append(roots)
        return _worker_observations(healthy[0])

    async with (
        asyncio.timeout(SNAPSHOT_TIMEOUT_S + 1.0),
        httpx.AsyncClient(transport=httpx.MockTransport(transport), trust_env=False) as client,
    ):
        exchange = AgentMessagePeerExchange(client, lambda node: httpx.URL(f"http://{node}"))
        relay = UserRelay(
            HostLocalAPI(
                writes=writes,
                apply=_unused,
                local_agents=lambda: fleet.mini,
                activity=activity.read,
                local_children=children,
            ),
            exchange=exchange,
            peer_nodes=frozenset({"air", "laptop-air"}),
        )
        status, body, _ = await relay.live_roster(b"{}")

    assert (status, cancelled) == (200, 1 if failure == "stall" else 0)
    _assert_isolated_roster_payload(
        body,
        failure=failure,
        fleet=fleet,
        local=local,
        healthy_root=healthy[0],
        children_calls=children_calls,
    )


def _assert_isolated_roster_payload(
    body: bytes,
    *,
    failure: str,
    fleet: _Fleet,
    local: Mapping[UUID, Harness],
    healthy_root: UUID,
    children_calls: list[tuple[UUID, ...]],
) -> None:
    payload = TypeAdapter(_Roster).validate_json(body)
    expected = [
        *(fleet.air if failure == "healthy" else ()),
        *fleet.laptop,
        *fleet.mini,
    ]
    assert [row["agent"] for row in payload["agents"]] == expected
    assert children_calls == []
    workers = next(
        row.get("subagents") for row in payload["agents"] if row["agent"] == healthy_root
    )
    assert workers is None
    expected_incomplete = [] if failure == "healthy" else ["air"]
    assert payload.get("unavailable_hosts") == expected_incomplete


async def test_route_and_roster_read_committed_snapshots_while_writers_hold_locks(
    tmp_path: Path,
) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    agent = fleet.mini[-1]
    node = writes.node
    activity = UserActivity(
        writes,
        {agent: Harness.MEIVA},
        lambda _agent: None,
        background(),
        {},
        {},
        running_turn_id=lambda _agent: None,
    )
    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused,
            local_agents=lambda: (agent,),
            activity=activity.read,
            local_children=activity.children,
        ),
        exchange=None,
    )
    with ExitStack() as locks:
        _ = locks.enter_context(node.commit_gate)
        _ = locks.enter_context(HOST_DB.write(node.host_db, timeout_s=0, darwin=False))
        agent_db = node.agent_state_dir / str(agent) / "agent.db"
        _ = locks.enter_context(AGENT_DB.write(agent_db, timeout_s=0, darwin=False))
        async with asyncio.timeout(1):
            hosted = await asyncio.to_thread(writes.hosts, agent)
            status, body, _ = await relay.live_roster(b"{}")
        assert hosted
        assert status == 200
        payload = TypeAdapter(_Roster).validate_json(body)
        assert [row["agent"] for row in payload["agents"]] == [agent]
        assert payload["unavailable_hosts"] == []


async def test_the_roster_keeps_an_agent_held_for_a_move(tmp_path: Path) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    agent = fleet.mini[-1]
    activity = UserActivity(
        writes,
        {agent: Harness.MEIVA},
        lambda _agent: None,
        background(),
        {},
        {},
        running_turn_id=lambda _agent: None,
    )
    api = HostLocalAPI(
        writes=writes,
        apply=_unused,
        local_agents=lambda: (),
        activity=activity.read,
        local_children=activity.children,
    )
    writes.pause(agent)

    assert [row.agent for row in (await api.local_roster(None)).agents] == [agent]


async def test_user_activity_caches_unchanged_worker_snapshots(tmp_path: Path) -> None:
    from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
        WorkerIdentity,
    )

    writes, fleet = _roster_fixture(tmp_path.resolve())
    parent, child = fleet.mini[0], fleet.mini[1]
    activity = UserActivity(
        writes,
        {parent: Harness.MEIVA, child: Harness.MEIVA},
        lambda _agent: None,
        background(),
        {},
        {child: WorkerIdentity(parent, "cached-worker", False, "gemini-4-neon")},
        running_turn_id=lambda _agent: None,
    )
    first = await activity.children(parent)
    assert len(first) == 1 and first[0].worker.agent == child

    child_db = writes.node.agent_state_dir / str(child) / "agent.db"
    child_db.chmod(0)
    try:
        second = await activity.children(parent)
        assert second == first
    finally:
        child_db.chmod(0o600)

    with AGENT_DB.write(child_db, timeout_s=1, darwin=False) as conn:
        _ = conn.execute("PRAGMA user_version = 7")
    child_db.chmod(0)
    try:
        third = await activity.children(parent)
        assert third == ()
    finally:
        child_db.chmod(0o600)


def test_visible_roster_keeps_active_workers_count_strictly_equal_to_active_subagents() -> None:
    from base.api_contracts.conversation.live_chat import (
        LiveOperations,
        LiveSubagent,
        LiveUserAgent,
        WorkerObservation,
    )
    from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_roster import (
        visible_roster,
    )

    root_stale = UUID("0190a000-0000-7000-8000-000000002101")
    root_mixed = UUID("0190a000-0000-7000-8000-000000000305")
    child_active = UUID("0190a000-0000-7000-8000-000000009694")
    caps = LiveOperations(stop=True)
    entries = {
        root_stale: LiveUserAgent(
            agent=root_stale,
            harness=Harness.ANTIGRAVITY,
            node="mini",
            capabilities=caps,
            status="running",
            alias="2101",
            active_workers_count=2,
            subagents=(
                LiveSubagent(
                    source="harness",
                    agent=None,
                    external_id="idle-harness",
                    label="Finished task",
                    status="idling",
                    harness=Harness.ANTIGRAVITY,
                    node="mini",
                    display_to_user=False,
                ),
            ),
        ),
        root_mixed: LiveUserAgent(
            agent=root_mixed,
            harness=Harness.ANTIGRAVITY,
            node="mini",
            capabilities=caps,
            status="running",
            alias="305",
            subagents=(
                LiveSubagent(
                    source="harness",
                    agent=None,
                    external_id="active-harness",
                    label="Codebase Researcher",
                    status="running",
                    harness=Harness.ANTIGRAVITY,
                    node="mini",
                    display_to_user=False,
                ),
            ),
            worker_observations=(
                WorkerObservation(
                    parent=root_mixed,
                    worker=LiveSubagent(
                        source="platform",
                        agent=child_active,
                        alias="9101",
                        label="Worker",
                        status="running",
                        harness=Harness.CODEX,
                        node="mini",
                        display_to_user=False,
                    ),
                ),
            ),
        ),
    }

    rows = {row["agent"]: row for row in visible_roster(entries, ())}
    stale_row = rows[str(root_stale)]
    assert stale_row.get("subagents") is None
    assert stale_row.get("active_workers_count") == 0

    mixed_row = rows[str(root_mixed)]
    from base.host.boundary.json_values import is_object_list

    mixed_subagents = mixed_row.get("subagents")
    assert is_object_list(mixed_subagents)
    assert len(mixed_subagents) == 2
    assert mixed_row.get("active_workers_count") == 2


def _hidden_worker_relay(
    writes: HostLocalWrites, parent: UUID, hidden: UUID, read: list[UUID]
) -> UserRelay:
    from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
        WorkerIdentity,
    )

    async def activity(agent: UUID, capabilities: LiveOperations, *_args: object, **_kw: object):
        read.append(agent)
        worker = None
        if agent == hidden:
            worker = LiveSubagent(
                agent=hidden,
                alias="77",
                status="idling",
                harness=Harness.MEIVA,
                node="mini",
                display_to_user=False,
            )
        return LiveUserAgent(
            agent=agent,
            harness=Harness.MEIVA,
            node="mini",
            capabilities=capabilities,
            alias="77" if agent == hidden else None,
            worker=worker,
            parent=LiveAgentParent(agent=parent) if agent == hidden else None,
        )

    async def children(*_roots: UUID, include_visible: bool = False) -> tuple[()]:
        del include_visible
        return ()

    return UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused,
            local_agents=lambda: (parent, hidden),
            activity=activity,
            local_children=children,
            workers={hidden: WorkerIdentity(parent, "worker", False, None)},
            alias_for={hidden: 77}.get,
        ),
        exchange=None,
    )


# meiva:note
# A host's finished hidden workers are not roster rows: they reach the roster through their
# parent. Reading every one of them overran the deadline and the local node reported itself
# incomplete in its own answer, so the roster never reads them unless the user opens one.
async def test_the_roster_reads_no_hidden_worker_and_the_local_node_is_complete(
    tmp_path: Path,
) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    parent, hidden = fleet.mini
    read: list[UUID] = []
    status, body, _ = await _hidden_worker_relay(writes, parent, hidden, read).live_roster(b"{}")
    assert status == 200 and read == [parent]
    payload = TypeAdapter(_Roster).validate_json(body)
    assert [row["agent"] for row in payload["agents"]] == [parent]
    assert payload["unavailable_hosts"] == []


@pytest.mark.parametrize("focus", ["77", "0190a000-0000-7000-8000-000000000015"])
async def test_a_focused_hidden_worker_is_listed_by_alias_or_uuid(
    tmp_path: Path, focus: str
) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    parent, hidden = fleet.mini
    assert str(hidden) == "0190a000-0000-7000-8000-000000000015"
    read: list[UUID] = []
    relay = _hidden_worker_relay(writes, parent, hidden, read)
    status, body, _ = await relay.live_roster(f'{{"focus":"{focus}"}}'.encode())
    assert status == 200 and sorted(read) == sorted([parent, hidden])
    payload = TypeAdapter(_Roster).validate_json(body)
    assert {row["agent"] for row in payload["agents"]} == {parent, hidden}


@pytest.mark.parametrize("raw", [b'{"focus":"0"}', b'{"focus":"x"}', b'{"other":1}'])
async def test_the_roster_refuses_anything_but_a_focus(tmp_path: Path, raw: bytes) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    parent, hidden = fleet.mini
    status, _, _ = await _hidden_worker_relay(writes, parent, hidden, []).live_roster(raw)
    assert status == 400


# meiva:note
# A peer request without a focus is byte-identical to the wire peers already accept.
def test_the_peer_roster_request_carries_a_focus_only_when_one_is_given() -> None:
    from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import (
        RosterFocus,
    )
    from meiva_meta_harness.fleet.user.user_wire import PeerDirectoryRequest

    assert PeerDirectoryRequest(ingress="air").wire() == b'{"ingress":"air"}'
    focused = PeerDirectoryRequest(ingress="air", focus=RosterFocus(alias="77"))
    assert PeerDirectoryRequest.model_validate_json(focused.wire()) == focused
    with pytest.raises(ValueError, match="exactly one"):
        _ = RosterFocus()


async def test_roster_skips_missing_ancestors_across_hosts(tmp_path: Path) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    root, child = fleet.mini
    archived, hidden = fleet.air[:2]
    relay = _hidden_worker_relay(writes, root, child, [])
    requests: list[str] = []

    async def activity(
        agent: UUID, capabilities: LiveOperations, *_args: object, **_kw: object
    ) -> LiveUserAgent:
        return LiveUserAgent(
            agent=agent,
            harness=Harness.MEIVA,
            node="mini",
            capabilities=capabilities,
            alias="10" if agent == root else "40",
            parent=LiveAgentParent(agent=archived) if agent == child else None,
        )

    async def transport(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        reply = LocalRosterSnapshot(
            node="air", agents=(), parents={archived: hidden, hidden: root}, workers=()
        )
        return httpx.Response(200, stream=httpx.ByteStream(reply.wire()))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport), trust_env=False
    ) as client:
        relay = replace(
            relay,
            local=replace(relay.local, activity=activity, workers={}),
            exchange=AgentMessagePeerExchange(client, lambda node: httpx.URL(f"http://{node}")),
            peer_nodes=frozenset({"air"}),
        )
        status, body, _ = await relay.live_roster(b"{}")
    assert status == 200 and requests == [USER_ROSTER_PATH]
    rows = {row.agent: row for row in AgentRoster.model_validate_json(body).agents}
    assert set(rows) == {root, child}
    assert rows[child].parent == LiveAgentParent(agent=root, alias="10")
