import asyncio
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import NamedTuple, NotRequired, TypedDict
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    LiveAgentParent,
    LiveDescendant,
    LiveOperations,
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
    roster_rows,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    write_label,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_record import (
    AgentRecord,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.deploy_tools.composition.tests.agent_list_fixture import read_list
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.fleet.user.user_relay import UserRelay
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
    reply = LocalRosterSnapshot(node=node, agents=rows, parents={}, parentless=agents, workers=())
    return httpx.Response(200, stream=httpx.ByteStream(reply.wire()))


async def _unused(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("Roster must not perform a user action")


class _VisibleRow(TypedDict):
    agent: UUID
    descendants: NotRequired[list[LiveDescendant]]


class _Roster(TypedDict):
    agents: list[_VisibleRow]
    unavailable_hosts: list[str]


def _worker_observations(parent: UUID) -> tuple[WorkerObservation, ...]:
    worker_ids = [UUID(f"0190b000-0000-7000-8000-{index:012x}") for index in range(5)]
    workers = [
        LiveDescendant(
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
            has_live_background=index == 4,
        )
        for index, worker_id in enumerate(worker_ids)
    ]
    return (
        WorkerObservation(parent=parent, worker=workers[0]),
        WorkerObservation(parent=worker_ids[0], worker=workers[1]),
        *(WorkerObservation(parent=parent, worker=worker) for worker in workers[2:]),
    )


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
            activities=activity.read_many,
            records=activity.records_of,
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
            status, body, _ = await read_list(relay)
        assert hosted
        assert status == 200
        payload = TypeAdapter(_Roster).validate_json(body)
        assert [row["agent"] for row in payload["agents"]] == [agent]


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
        activities=activity.read_many,
        records=activity.records_of,
        local_children=activity.children,
    )
    writes.pause(agent)

    assert [row.agent for row in (await api.read_roster())[0].agents] == [agent]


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
    child_db = writes.node.agent_state_dir / str(child) / "agent.db"
    with writes.changes.hear_commits(writes.node.agent_state_dir):
        first = await activity.children(parent)
        assert len(first) == 1 and first[0].worker.agent == child
        child_db.chmod(0)
        try:
            assert await activity.children(parent) == first
        finally:
            child_db.chmod(0o600)

        with AGENT_DB.write(child_db, timeout_s=1, darwin=False) as conn:
            _ = write_label(conn, "renamed")
        child_db.chmod(0)
        try:
            assert await activity.children(parent) == ()
        finally:
            child_db.chmod(0o600)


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
            worker = LiveDescendant(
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

    async def activities(
        agents: Sequence[UUID],
        capabilities: LiveOperations,
        *,
        include_schedules: bool,
        include_workers: bool = False,
    ) -> tuple[LiveUserAgent, ...]:
        return tuple(
            [
                await activity(
                    agent,
                    capabilities,
                    include_schedules=include_schedules,
                    include_workers=include_workers,
                )
                for agent in agents
            ]
        )

    async def records(agents: Sequence[UUID]) -> dict[UUID, AgentRecord]:
        record = AgentRecord(None, 0, None, 0, (), None, None, "", None, None)
        return dict.fromkeys(agents, record)

    async def children(*_roots: UUID, include_visible: bool = False) -> tuple[()]:
        del include_visible
        return ()

    return UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=_unused,
            local_agents=lambda: (parent, hidden),
            activity=activity,
            activities=activities,
            records=records,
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
    status, body, _ = await read_list(_hidden_worker_relay(writes, parent, hidden, read))
    assert status == 200 and read == [parent]
    payload = TypeAdapter(_Roster).validate_json(body)
    assert [row["agent"] for row in payload["agents"]] == [parent]


@pytest.mark.parametrize("focus", ["77", "0190a000-0000-7000-8000-000000000015"])
async def test_a_focused_hidden_worker_is_listed_by_alias_or_uuid(
    tmp_path: Path, focus: str
) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    parent, hidden = fleet.mini
    assert str(hidden) == "0190a000-0000-7000-8000-000000000015"
    read: list[UUID] = []
    relay = _hidden_worker_relay(writes, parent, hidden, read)
    status, body, _ = await read_list(relay, focus=focus)
    assert status == 200 and sorted(read) == sorted([parent, hidden])
    payload = TypeAdapter(_Roster).validate_json(body)
    assert {row["agent"] for row in payload["agents"]} == {parent, hidden}


async def test_roster_skips_missing_ancestors_across_hosts(tmp_path: Path) -> None:
    writes, fleet = _roster_fixture(tmp_path.resolve())
    root, child = fleet.mini
    archived, hidden = fleet.air[:2]
    relay = _hidden_worker_relay(writes, root, child, [])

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

    async def activities(
        agents: Sequence[UUID], capabilities: LiveOperations, **_kw: object
    ) -> tuple[LiveUserAgent, ...]:
        return tuple([await activity(agent, capabilities) for agent in agents])

    local = replace(relay.local, activity=activity, activities=activities, workers={})
    # What `air` streams: nothing to list, only the edges above this Host's child.
    theirs = LocalRosterSnapshot(
        node="air", agents=(), parents={archived: hidden, hidden: root}, workers=()
    )
    mine = (await local.read_roster())[0]
    agents = tuple(roster_rows(None, (mine, theirs)))
    rows = {
        row.agent: row
        for row in TypeAdapter(tuple[LiveUserAgent, ...]).validate_python(agents, strict=False)
    }
    assert set(rows) == {root, child}
    assert rows[child].parent == LiveAgentParent(agent=root, alias="10")
