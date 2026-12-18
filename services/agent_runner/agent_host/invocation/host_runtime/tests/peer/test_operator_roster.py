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
from base.api_contracts.live_chat import AgentRoster, LiveAgentParent, LiveSubagent
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    OPERATOR,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.write import write_transaction
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_activity import (
    OperatorActivity,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_relay import (
    OperatorRelay,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_wire import (
    OPERATOR_LINEAGE_PATH,
    OPERATOR_ROSTER_PATH,
    LiveOperations,
    LiveOperatorAgent,
    PeerLineageRequest,
    PeerRosterReply,
    WorkerObservation,
)

_NOW = datetime(2026, 12, 14, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"roster must not wake {agent}")


class _Fleet(NamedTuple):
    air: tuple[UUID, ...]
    laptop: tuple[UUID, ...]
    mini: tuple[UUID, ...]


def _roster_fixture(home: Path) -> tuple[HostLocalWrites, _Fleet]:
    membership = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS[OPERATOR]), verify_document(membership).revision.digest
    )
    node = HostLocalNode(home, home / "node.db", log, "mini", False, 2, Lock())
    writes = HostLocalWrites(node, lambda _principal, _agent: False, _NoWake())
    writes.append_membership(membership)
    hosted: dict[str, list[UUID]] = {"air": [], "laptop-air": [], "mini": []}
    for i, audience in enumerate(("air",) * 12 + ("laptop-air",) * 8 + ("mini",) * 2):
        agent = UUID(f"0190a000-0000-7000-8000-{i:012x}")
        hosted[audience].append(agent)
        if audience != node.local_node:
            continue
        (home / str(agent)).mkdir()
        origin = signed_link(
            index=0,
            host=audience,
            kind=LinkKind.ORIGIN,
            previous=None,
            signer=OPERATOR,
            agent=agent,
        )
        writes.activate(agent, (origin,))
        record_local(writes.node.node_database, writes.node.local_node, agent)
    return writes, _Fleet(tuple(hosted["air"]), tuple(hosted["laptop-air"]), tuple(hosted["mini"]))


def _peer_roster(node: str, agents: tuple[UUID, ...]) -> httpx.Response:
    rows = tuple(
        LiveOperatorAgent(
            agent=agent,
            harness=Harness.MEIVA,
            node=node,
            capabilities=LiveOperations(submit=False, stop=False),
        )
        for agent in agents
    )
    reply = PeerRosterReply[LiveOperatorAgent](node=node, agents=rows)
    return httpx.Response(200, stream=httpx.ByteStream(reply.wire()))


async def _unused(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("Roster must not perform an operator action")


class _VisibleRow(TypedDict):
    agent: UUID
    subagents: NotRequired[list[LiveSubagent]]
    active_workers_count: NotRequired[int]


class _Roster(TypedDict):
    agents: list[_VisibleRow]
    incomplete_nodes: NotRequired[list[str]]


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
    assert request.url.path == "/host-local/operator-peer-roster"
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
    activity = OperatorActivity(writes, local, None, lambda _agent: (), {}, {})
    blocked = asyncio.Event()
    cancelled = 0
    children_calls: list[tuple[UUID, ...]] = []

    def mark_cancelled() -> None:
        nonlocal cancelled
        cancelled += 1

    async def transport(request: httpx.Request) -> httpx.Response:
        return await _peer_response_for_failure(request, fleet, failure, blocked, mark_cancelled)

    async def children(
        *roots: UUID, membership_verified: bool = False
    ) -> tuple[WorkerObservation, ...]:
        assert membership_verified
        children_calls.append(roots)
        return _worker_observations(healthy[0])

    async with (
        asyncio.timeout(2),
        httpx.AsyncClient(transport=httpx.MockTransport(transport), trust_env=False) as client,
    ):
        exchange = AgentMessagePeerExchange(client, lambda node: httpx.URL(f"http://{node}"))
        relay = OperatorRelay(
            writes,
            _unused,
            lambda: fleet.mini,
            exchange,
            lambda: _NOW,
            activity.read,
            children,
            roster_deadline=0.75,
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
        *fleet.laptop-air,
        *fleet.mini,
    ]
    assert [row["agent"] for row in payload["agents"]] == expected
    assert children_calls == [tuple(agent for agent in expected if agent not in local)]
    workers = next(
        row.get("subagents") for row in payload["agents"] if row["agent"] == healthy_root
    )
    assert workers is not None and len(workers) == 4
    assert {worker.active_workers_count for worker in workers} == {0, 1}
    expected_incomplete = None if failure == "healthy" else ["air"]
    assert payload.get("incomplete_nodes") == expected_incomplete


async def test_route_and_roster_read_committed_snapshots_while_writers_hold_locks(
    tmp_path: Path,
) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    agent = fleet.mini[-1]
    node = writes.node
    activity = OperatorActivity(writes, {agent: Harness.MEIVA}, None, lambda _agent: (), {}, {})
    relay = OperatorRelay(
        writes,
        _unused,
        lambda: (agent,),
        None,
        lambda: _NOW,
        activity.read,
        activity.children,
    )
    with ExitStack() as locks:
        _ = locks.enter_context(node.commit_gate)
        for database in (node.node_database, node.agent_state_dir / str(agent) / "agent.db"):
            _ = locks.enter_context(write_transaction(database, timeout_s=0, darwin=False))
        async with asyncio.timeout(1):
            _, placement, _ = await asyncio.to_thread(writes.read_route_snapshot, agent)
            status, body, _ = await relay.live_roster(b"{}")
        assert placement.host_node == node.local_node
        assert status == 200
        payload = TypeAdapter(_Roster).validate_json(body)
        assert [row["agent"] for row in payload["agents"]] == [agent]
        assert "incomplete_nodes" not in payload


async def test_operator_activity_caches_unchanged_worker_snapshots(tmp_path: Path) -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_activity import (
        WorkerIdentity,
    )

    writes, fleet = _roster_fixture(tmp_path.resolve())
    parent, child = fleet.mini[0], fleet.mini[1]
    activity = OperatorActivity(
        writes,
        {parent: Harness.MEIVA, child: Harness.MEIVA},
        None,
        lambda _agent: (),
        {},
        {child: WorkerIdentity(parent, 9001, "cached-worker", False, "gemini-4-neon")},
    )
    first = await activity.children(parent, membership_verified=True)
    assert len(first) == 1 and first[0].worker.agent == child

    child_db = writes.node.agent_state_dir / str(child) / "agent.db"
    child_db.chmod(0)
    try:
        second = await activity.children(parent, membership_verified=True)
        assert second == first
    finally:
        child_db.chmod(0o600)

    with write_transaction(child_db, timeout_s=1, darwin=False) as conn:
        _ = conn.execute("PRAGMA user_version = 7")
    child_db.chmod(0)
    try:
        third = await activity.children(parent, membership_verified=True)
        assert third == ()
    finally:
        child_db.chmod(0o600)


def test_visible_roster_keeps_active_workers_count_strictly_equal_to_active_subagents() -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_roster import (
        visible_roster,
    )
    from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_wire import (
        LiveOperations,
        LiveOperatorAgent,
        LiveSubagent,
        WorkerObservation,
    )

    root_stale = UUID("0190a000-0000-7000-8000-000000002101")
    root_mixed = UUID("0190a000-0000-7000-8000-000000000305")
    child_active = UUID("0190a000-0000-7000-8000-000000009694")
    caps = LiveOperations(submit=True, stop=True)
    entries = {
        root_stale: LiveOperatorAgent(
            agent=root_stale,
            harness=Harness.ANTIGRAVITY,
            node="mini",
            capabilities=caps,
            status="running",
            alias="2697",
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
        root_mixed: LiveOperatorAgent(
            agent=root_mixed,
            harness=Harness.ANTIGRAVITY,
            node="mini",
            capabilities=caps,
            status="running",
            alias="405",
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
                        alias="9694",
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


_EXTERNAL = UUID("0190a000-0000-7000-8000-0000000000e1")
_HIDDEN_WORKER = UUID("0190b000-0000-7000-8000-0000000000a1")
_SHOWN_WORKER = UUID("0190b000-0000-7000-8000-0000000000a4")


def _platform_worker(agent: UUID, status: Literal["running", "idling"]) -> LiveSubagent:
    return LiveSubagent(
        source="platform",
        agent=agent,
        label="Worker",
        status=status,
        harness=Harness.CODEX,
        node="mini",
        display_to_user=False,
    )


def _external_spawner_roster() -> list[dict[str, object]]:
    from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_roster import (
        external_roster_roots,
        visible_roster,
    )

    shown = _platform_worker(_SHOWN_WORKER, "running").model_copy(update={"display_to_user": True})
    entries = {
        _SHOWN_WORKER: LiveOperatorAgent(
            agent=_SHOWN_WORKER,
            harness=Harness.CODEX,
            node="mini",
            capabilities=LiveOperations(submit=True, stop=True),
            status="running",
            alias="31",
            parent=LiveAgentParent(agent=_EXTERNAL),
            worker=shown,
        )
    }
    harness_child = {"source": "harness", "external_id": "research", "status": "running"}
    external_rows: list[Mapping[str, object]] = [
        {"agent": str(_EXTERNAL), "alias": "17", "subagents": [harness_child]},
        {"agent": "not-a-uuid", "alias": "x"},
    ]
    grandchild = UUID("0190b000-0000-7000-8000-0000000000a2")
    idle = UUID("0190b000-0000-7000-8000-0000000000a3")
    observations = (
        WorkerObservation(parent=_EXTERNAL, worker=_platform_worker(_HIDDEN_WORKER, "running")),
        WorkerObservation(parent=_HIDDEN_WORKER, worker=_platform_worker(grandchild, "running")),
        WorkerObservation(parent=_EXTERNAL, worker=_platform_worker(idle, "idling")),
    )
    assert external_roster_roots(external_rows) == (_EXTERNAL,)
    return visible_roster(entries, observations, external_agents=external_rows)


def test_visible_roster_nests_cluster_workers_under_their_external_spawner() -> None:
    from base.host.boundary.json_values import is_object_dict, is_object_list

    by_agent = {str(row.get("agent")): row for row in _external_spawner_roster()}

    assert str(_HIDDEN_WORKER) not in by_agent
    assert by_agent[str(_SHOWN_WORKER)].get("parent") == {"agent": str(_EXTERNAL), "alias": None}
    assert by_agent["not-a-uuid"] == {"agent": "not-a-uuid", "alias": "x"}
    external_row = by_agent[str(_EXTERNAL)]
    subagents = external_row.get("subagents")
    assert is_object_list(subagents)
    items = [item for item in subagents if is_object_dict(item)]
    assert sorted(str(item.get("agent") or item.get("external_id")) for item in items) == sorted(
        [str(_HIDDEN_WORKER), "research"]
    )
    assert external_row.get("active_workers_count") == 2
    nested = next(item for item in items if item.get("agent") is not None)
    assert nested.get("active_workers_count") == 1


def _hidden_worker_relay(
    writes: HostLocalWrites, parent: UUID, hidden: UUID, read: list[UUID]
) -> OperatorRelay:
    from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_activity import (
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
        return LiveOperatorAgent(
            agent=agent,
            harness=Harness.MEIVA,
            node="mini",
            capabilities=capabilities,
            alias="77" if agent == hidden else None,
            worker=worker,
            parent=LiveAgentParent(agent=parent) if agent == hidden else None,
        )

    async def children(*_roots: UUID, membership_verified: bool = False):
        return ()

    return OperatorRelay(
        writes,
        _unused,
        lambda: (parent, hidden),
        None,
        lambda: _NOW,
        activity,
        children,
        workers={hidden: WorkerIdentity(parent, 77, "worker", False, None)},
    )


# meiva:note
# A host's finished hidden workers are not roster rows: they reach the roster through their
# parent. Reading every one of them overran the deadline and the local node reported itself
# incomplete in its own answer, so the roster never reads them unless the operator opens one.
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
    assert "incomplete_nodes" not in payload


@pytest.mark.parametrize("error", [ValueError, TimeoutError])
async def test_roster_keeps_external_base_rows_if_worker_enrichment_fails(
    tmp_path: Path, error: type[Exception]
) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    agent = "0190a000-0000-7000-8000-000000001234"
    external = {
        "agent": agent,
        "harness": "external_mcp",
        "node": "mini",
        "alias": "123",
        "status": "online",
        "kind": "external",
        "capabilities": {"submit": True, "stop": False},
    }
    reads: list[UUID] = []

    async def children(
        *roots: UUID, membership_verified: bool = False
    ) -> tuple[WorkerObservation, ...]:
        reads.extend(roots)
        raise error("worker observations unavailable")

    parent, hidden = fleet.mini
    relay = replace(
        _hidden_worker_relay(writes, parent, hidden, []),
        external_rows=lambda: [external],
        local_children=children,
    )
    status, body, _ = await relay.live_roster(b"{}")
    roster = AgentRoster.model_validate_json(body)
    assert status == 200
    assert [str(row.agent) for row in roster.agents] == [str(fleet.mini[0]), agent]
    assert roster.agents[-1].status == "online"
    assert reads == [UUID(agent)]
    assert roster.incomplete == ()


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
    from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_wire import (
        PeerDirectoryRequest,
        RosterFocus,
    )

    assert PeerDirectoryRequest(ingress="air").wire() == b'{"ingress":"air"}'
    focused = PeerDirectoryRequest(ingress="air", focus=RosterFocus(alias="77"))
    assert PeerDirectoryRequest.model_validate_json(focused.wire()) == focused
    with pytest.raises(ValueError, match="exactly one"):
        _ = RosterFocus()


@pytest.mark.parametrize("peer_supports_lineage", [True, False])
async def test_roster_skips_missing_ancestors_across_hosts(
    tmp_path: Path, peer_supports_lineage: bool
) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    root, child = fleet.mini
    archived, hidden = fleet.air[:2]
    parent_links: list[tuple[UUID, ...]] = []
    relay = _hidden_worker_relay(writes, root, child, [])

    async def activity(
        agent: UUID, capabilities: LiveOperations, *_args: object, **_kw: object
    ) -> LiveOperatorAgent:
        return LiveOperatorAgent(
            agent=agent,
            harness=Harness.MEIVA,
            node="mini",
            capabilities=capabilities,
            alias="10" if agent == root else "40",
            parent=LiveAgentParent(agent=archived) if agent == child else None,
        )

    # The old endpoint and its response stay readable throughout a rolling upgrade.
    async def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == OPERATOR_ROSTER_PATH:
            return _peer_roster("air", ())
        assert request.url.path == OPERATOR_LINEAGE_PATH
        parent_links.append(PeerLineageRequest.model_validate_json(request.content).agents)
        if not peer_supports_lineage:
            return httpx.Response(404)
        status, body, _ = await archive.receive_lineage(request.content)
        return httpx.Response(status, stream=httpx.ByteStream(body))

    archive = replace(
        relay,
        workers={},
        unlisted_parents={archived: hidden, hidden: root},
        writes=replace(writes, node=replace(writes.node, local_node="air")),
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport), trust_env=False
    ) as client:
        relay = replace(
            relay,
            activity=activity,
            workers={},
            exchange=AgentMessagePeerExchange(client, lambda node: httpx.URL(f"http://{node}")),
            peer_nodes=frozenset({"air"}),
        )
        status, body, _ = await relay.live_roster(b"{}")

    assert status == 200 and parent_links == [(archived,)]
    rows = {row.agent: row for row in AgentRoster.model_validate_json(body).agents}
    assert set(rows) == {root, child}
    assert rows[child].parent == (
        LiveAgentParent(agent=root, alias="10") if peer_supports_lineage else None
    )
