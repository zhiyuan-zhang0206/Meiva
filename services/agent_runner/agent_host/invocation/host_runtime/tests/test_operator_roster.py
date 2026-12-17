import asyncio
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Literal, NotRequired, TypedDict
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import LiveSubagent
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
    LiveOperations,
    LiveOperatorAgent,
    OperatorCall,
    OperatorPeerGrant,
    OperatorReply,
    WorkerObservation,
)

_NOW = datetime(2026, 12, 14, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"roster must not wake {agent}")


def _roster_fixture(home: Path) -> tuple[HostLocalWrites, tuple[OperatorPeerGrant, ...]]:
    membership = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS[OPERATOR]), verify_document(membership).revision.digest
    )
    node = HostLocalNode(home, home / "node.db", log, "mini", False, 2, Lock())
    writes = HostLocalWrites(node, lambda _principal, _agent: False, _NoWake())
    writes.append_membership(membership)
    grants: list[OperatorPeerGrant] = []
    for i, audience in enumerate(("air",) * 12 + ("laptop-air",) * 8 + ("mini",) * 2):
        agent = UUID(f"0190a000-0000-7000-8000-{i:012x}")
        (home / str(agent)).mkdir()
        origin = signed_link(
            index=0,
            host=audience,
            kind=LinkKind.ORIGIN,
            previous=None,
            signer=OPERATOR,
            agent=agent,
        )
        if audience == node.local_node:
            writes.activate(agent, (origin,))
        else:
            writes.observe(agent, (origin,))
        grant = OperatorPeerGrant(
            domain="meiva.operator-peer-grant.v1",
            cluster=CLUSTER,
            ingress=node.local_node,
            audience=audience,
            agent=agent,
            generation=0,
            actions=("timeline",),
        )
        grants.append(grant)
    return writes, tuple(grants)


def _signed_capabilities(
    request: httpx.Request, audience: str, status: Literal[200, 404, 503] = 200
) -> httpx.Response:
    call = OperatorCall.model_validate_json(request.content)
    row = LiveOperatorAgent(
        agent=call.agent,
        generation=0,
        harness=Harness.MEIVA,
        node=audience,
        capabilities=LiveOperations(submit=False, stop=False),
    )
    reply = OperatorReply(
        status=status,
        values=row.model_dump(mode="json") if status == 200 else {},
    )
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
    failure: str,
    blocked: asyncio.Event,
    on_cancel: Callable[[], None],
) -> httpx.Response:
    audience = request.url.host
    if failure == "healthy" or audience != "air":
        return _signed_capabilities(request, audience)
    if failure == "stall":
        try:
            _ = await blocked.wait()
        finally:
            on_cancel()
    if failure == "transport":
        raise httpx.ConnectError("peer offline")
    if failure.startswith("http-"):
        return httpx.Response(int(failure.removeprefix("http-")))
    return _signed_capabilities(request, audience, 404 if failure == "signed-404" else 503)


@pytest.mark.parametrize(
    "failure", ["healthy", "stall", "transport", "http-503", "signed-503", "http-404", "signed-404"]
)
async def test_live_roster_isolates_an_unavailable_host(
    tmp_path: Path,
    failure: Literal[
        "healthy", "stall", "transport", "http-503", "signed-503", "http-404", "signed-404"
    ],
) -> None:
    writes, grants = _roster_fixture(tmp_path.resolve())
    local = {grant.agent: Harness.MEIVA for grant in grants if grant.audience == "mini"}
    healthy = [grant.agent for grant in grants if grant.audience == "laptop-air"]
    activity = OperatorActivity(writes, local, None, lambda _agent, _generation: (), {}, {})
    blocked = asyncio.Event()
    cancelled = 0
    children_calls: list[tuple[UUID, ...]] = []

    def mark_cancelled() -> None:
        nonlocal cancelled
        cancelled += 1

    async def transport(request: httpx.Request) -> httpx.Response:
        return await _peer_response_for_failure(request, failure, blocked, mark_cancelled)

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
            grants,
            exchange,
            lambda: _NOW,
            activity.read,
            children,
            roster_deadline=0.75,
        )
        status, body, _ = await relay.live_roster(b"{}")

    assert (status, cancelled) == (200, 4 if failure == "stall" else 0)
    _assert_isolated_roster_payload(
        body,
        failure=failure,
        grants=grants,
        local=local,
        healthy_root=healthy[0],
        children_calls=children_calls,
    )


def _assert_isolated_roster_payload(
    body: bytes,
    *,
    failure: str,
    grants: tuple[OperatorPeerGrant, ...],
    local: Mapping[UUID, Harness],
    healthy_root: UUID,
    children_calls: list[tuple[UUID, ...]],
) -> None:
    payload = TypeAdapter(_Roster).validate_json(body)
    expected = [grant.agent for grant in grants if failure == "healthy" or grant.audience != "air"]
    assert [row["agent"] for row in payload["agents"]] == expected
    assert children_calls == [tuple(agent for agent in expected if agent not in local)]
    workers = next(
        row.get("subagents") for row in payload["agents"] if row["agent"] == healthy_root
    )
    assert workers is not None and len(workers) == 4
    assert {worker.active_workers_count for worker in workers} == {0, 1}
    expected_incomplete = (
        ["air"] if failure in {"stall", "transport", "http-503", "signed-503"} else None
    )
    assert payload.get("incomplete_nodes") == expected_incomplete


async def test_route_and_roster_read_committed_snapshots_while_writers_hold_locks(
    tmp_path: Path,
) -> None:
    writes, grants = _roster_fixture(tmp_path.resolve())
    grant = grants[-1]
    node = writes.node
    activity = OperatorActivity(
        writes, {grant.agent: Harness.MEIVA}, None, lambda _agent, _generation: (), {}, {}
    )
    relay = OperatorRelay(
        writes,
        _unused,
        (grant,),
        None,
        lambda: _NOW,
        activity.read,
        activity.children,
    )
    with ExitStack() as locks:
        _ = locks.enter_context(node.commit_gate)
        for database in (node.node_database, node.agent_state_dir / str(grant.agent) / "agent.db"):
            _ = locks.enter_context(write_transaction(database, timeout_s=0, darwin=False))
        async with asyncio.timeout(1):
            _, placement, _ = await asyncio.to_thread(writes.read_route_snapshot, grant.agent)
            status, body, _ = await relay.live_roster(b"{}")
        assert placement.host_node == node.local_node
        assert status == 200
        payload = TypeAdapter(_Roster).validate_json(body)
        assert [row["agent"] for row in payload["agents"]] == [grant.agent]
        assert "incomplete_nodes" not in payload


async def test_operator_activity_caches_unchanged_worker_snapshots(tmp_path: Path) -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_activity import (
        WorkerIdentity,
    )

    writes, grants = _roster_fixture(tmp_path.resolve())
    local_agents = [grant.agent for grant in grants if grant.audience == "mini"]
    parent, child = local_agents[0], local_agents[1]
    activity = OperatorActivity(
        writes,
        {parent: Harness.MEIVA, child: Harness.MEIVA},
        None,
        lambda _agent, _generation: (),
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
            generation=1,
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
            generation=1,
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
            generation=1,
            harness=Harness.CODEX,
            node="mini",
            capabilities=LiveOperations(submit=True, stop=True),
            status="running",
            alias="31",
            worker_parent=_EXTERNAL,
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
    assert by_agent[str(_SHOWN_WORKER)].get("parent_alias") == "17"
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
