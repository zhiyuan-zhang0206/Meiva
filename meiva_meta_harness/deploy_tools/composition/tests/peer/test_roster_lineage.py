"""A listed Agent nests under its nearest listed ancestor across Agents missing from the roster."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import NotRequired, TypedDict
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    LiveAgentParent,
    LiveOperations,
    LiveUserAgent,
)
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.callers import UserCaller
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    background,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
    UserCapability,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    UserNest,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    HostLocalAPI,
    LocalRosterSnapshot,
    roster_answer,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.lineage import (
    named_agents,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
    worker_identity,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_roster import (
    roster_parent_links,
    visible_roster,
)
from meiva_meta_harness.deploy_tools.composition.host_process import agent_nester
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import PULL_TIMEOUT_S
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.fleet.user.user_wire import USER_BIRTHS_PATH


class _Parent(TypedDict):
    agent: str


class _Row(TypedDict):
    agent: str
    parent: NotRequired[_Parent]
    nested_under: NotRequired[str]
    active: NotRequired[bool]
    active_descendants_count: NotRequired[int]


class _Roster(TypedDict):
    agents: list[_Row]


_ROSTER = TypeAdapter(_Roster)
_ROWS = TypeAdapter(list[_Row])
_SECONDS = TypeAdapter(float)
_CEO = UUID("0190a000-0000-7000-8000-000000000101")
_LEAD = UUID("0190a000-0000-7000-8000-000000000102")
_WORKER = UUID("0190a000-0000-7000-8000-000000000103")
_NUMBERS = {_CEO: 101, _LEAD: 102, _WORKER: 103}


def _row(agent: UUID, parent: UUID | None = None, *, working: bool = False) -> LiveUserAgent:
    return LiveUserAgent(
        agent=agent,
        harness=Harness.CLAUDE_CODE,
        node="mini",
        capabilities=LiveOperations(stop=True),
        alias=None if agent not in _NUMBERS else str(_NUMBERS[agent]),
        status="running" if working else "idling",
        working=working,
        parent=None if parent is None else LiveAgentParent(agent=parent),
    )


def _parents(rows: list[_Row]) -> dict[str, str | None]:
    return {row["agent"]: row["parent"]["agent"] if "parent" in row else None for row in rows}


# meiva:note
# An agent whose runtime resume is refused at startup leaves the live roster while its registry
# entry still names its parent. Its child must nest under that parent, not surface beside it.
def test_a_child_of_an_agent_absent_from_the_roster_nests_under_its_nearest_listed_ancestor() -> (
    None
):
    agents = (_row(_CEO), _row(_WORKER, _LEAD, working=True))
    registry = {_LEAD: _CEO, _WORKER: _LEAD}
    snapshot = LocalRosterSnapshot(
        node="mini",
        agents=agents,
        workers=(),
        parents=registry | roster_parent_links({row.agent: row for row in agents}, ()),
    )
    status, body, _ = roster_answer(None, (snapshot,), ())
    assert status == 200
    rows = _ROSTER.validate_json(body)["agents"]
    assert _parents(rows) == {str(_CEO): None, str(_WORKER): str(_CEO)}
    ceo = next(row for row in rows if row["agent"] == str(_CEO))
    assert ceo.get("active") is True and ceo.get("active_descendants_count") == 1


def _visible_parents(
    entries: Mapping[UUID, LiveUserAgent], links: Mapping[UUID, UUID]
) -> dict[str, str | None]:
    rows = visible_roster(dict(entries), (), parent_links=links)
    return _parents(_ROWS.validate_json(TypeAdapter(list[dict[str, object]]).dump_json(rows)))


def test_a_multi_hop_chain_of_absent_agents_bridges_to_the_nearest_listed_ancestor() -> None:
    first = UUID("0190a000-0000-7000-8000-00000000a001")
    second = UUID("0190a000-0000-7000-8000-00000000a002")
    leaf = UUID("0190a000-0000-7000-8000-00000000a003")
    entries = {_CEO: _row(_CEO), leaf: _row(leaf, second)}
    links = {first: _CEO, second: first, leaf: second}
    assert _visible_parents(entries, links) == {str(_CEO): None, str(leaf): str(_CEO)}


def test_a_cycle_among_absent_agents_leaves_the_listed_child_at_the_top_level() -> None:
    first = UUID("0190a000-0000-7000-8000-00000000b001")
    second = UUID("0190a000-0000-7000-8000-00000000b002")
    leaf = UUID("0190a000-0000-7000-8000-00000000b003")
    entries = {_CEO: _row(_CEO), leaf: _row(leaf, first)}
    links = {first: second, second: first, leaf: first}
    assert _visible_parents(entries, links) == {str(_CEO): None, str(leaf): None}


_A = UUID("0190d000-0000-7000-8000-000000000001")
_B = UUID("0190d000-0000-7000-8000-000000000002")
_C = UUID("0190d000-0000-7000-8000-000000000003")


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


async def _unused_apply(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("roster reads must stay read-only")


@dataclass(frozen=True)
class _Host:
    api: HostLocalAPI
    registry: HostRegistry
    user: UserCapability

    async def nest(self, agent: UUID, under: UUID | None) -> None:
        status, _, _ = await self.user.nest(
            UserCaller("mini"), UserNest(agent=agent, nested_under=under)
        )
        assert status == 200


def _host(
    home: Path,
    node: str,
    born: Mapping[UUID, UUID | None],
    running: frozenset[UUID],
    *,
    hidden: frozenset[UUID] = frozenset(),
    stopped: frozenset[UUID] = frozenset(),
) -> _Host:
    """A Host on real databases, having the Agents of `born`, each with its birth parent."""
    database = home / "state" / "host.db"
    writes = HostLocalWrites(
        HostLocalNode(
            home / "state" / "agents",
            database,
            CLUSTER,
            frozenset({"mini", "air", "other"}),
            node,
            False,
            2,
            Lock(),
        ),
        lambda _principal, _agent: True,
        _NoWake(),
    )
    (home / "state" / "agents").mkdir(parents=True)
    registry = HostRegistry(home, darwin=False, now=system_clock().now)
    registry.seed(source_sha256="fixture")
    workers: dict[UUID, WorkerIdentity] = {}
    for agent, parent in born.items():
        entry = AgentConfig(
            agent=agent,
            workspace=home,
            activate=True,
            parent=parent,
            display_to_user=agent not in hidden,
        )
        registry.register(entry)
        (home / "state" / "agents" / str(agent)).mkdir()
        writes.activate(agent)
        if (identity := worker_identity(entry)) is not None:
            workers[agent] = identity
    live = tuple(agent for agent in born if agent not in stopped)
    activity = UserActivity(
        writes,
        dict.fromkeys(live, Harness.CLAUDE_CODE),
        lambda _agent: None,
        background(),
        {},
        workers,
        lambda _agents: {},
        running_turn_id=lambda agent: "turn" if agent in running else None,
    )
    api = HostLocalAPI(
        writes=writes,
        apply=_unused_apply,
        local_agents=lambda: live,
        activity=activity.read,
        local_children=activity.children,
        workers=workers,
    )
    access = UserAccess(
        writes=writes,
        require_agent=lambda agent: agent,
        nest=agent_nester(registry, writes, workers),
    )
    return _Host(api, registry, UserCapability(access))


async def _cluster_rows(*hosts: _Host) -> dict[str, _Row]:
    snapshots = [await host.api.local_roster(None) for host in hosts]
    wired = tuple(LocalRosterSnapshot.model_validate_json(one.wire()) for one in snapshots)
    status, body, _ = roster_answer(None, wired, ())
    assert status == 200
    return {row["agent"]: row for row in _ROSTER.validate_json(body)["agents"]}


async def test_a_nesting_on_the_childs_host_counts_under_a_parent_on_another_host(
    tmp_path: Path,
) -> None:
    mini = _host(tmp_path / "mini", "mini", {_A: None}, frozenset())
    air = _host(tmp_path / "air", "air", {_B: None}, frozenset({_B}))

    await air.nest(_B, _A)

    rows = await _cluster_rows(mini, air)
    assert _parents(list(rows.values())) == {str(_A): None, str(_B): str(_A)}
    assert rows[str(_A)].get("active_descendants_count") == 1

    async def subtrees(
        roots: tuple[UUID, ...], _skip: frozenset[str], _seconds: float
    ) -> tuple[tuple[LocalRosterSnapshot, ...], tuple[str, ...]]:
        return (await air.api.local_subtree(roots),), ()

    assert (await mini.api.agent_liveness(_A, subtrees)).derived.active


async def test_nestings_that_close_a_cycle_leave_the_birth_record(tmp_path: Path) -> None:
    mini = _host(tmp_path / "mini", "mini", {_A: None, _C: None}, frozenset())
    air = _host(tmp_path / "air", "air", {_B: _A}, frozenset())

    # Each Host accepts its own write: A under its own child closes a cycle.
    await mini.nest(_A, _B)

    rows = await _cluster_rows(mini, air)
    assert _parents(list(rows.values())) == {str(_A): None, str(_B): str(_A), str(_C): None}
    # The user still sees the link that does not count, to take it off.
    assert rows[str(_A)].get("nested_under") == str(_B)


async def test_a_chain_through_an_unlisted_agent_on_another_host_is_asked_for_when_needed(
    tmp_path: Path,
) -> None:
    # On `air`, the listed `_A` was born of an unlisted Agent of `mini`, born of `other`'s `_C`.
    middle = UUID("0190d000-0000-7000-8000-000000000004")
    root = UUID("0190d000-0000-7000-8000-000000000005")
    # A finished tree of `mini` that no row anywhere leads to.
    finished, its_worker = (
        UUID("0190d000-0000-7000-8000-000000000006"),
        UUID("0190d000-0000-7000-8000-000000000007"),
    )
    hosts = {
        "air": _host(tmp_path / "air", "air", {_A: middle}, frozenset({_A})),
        "mini": _host(
            tmp_path / "mini",
            "mini",
            {root: None, middle: _C, finished: None, its_worker: finished},
            frozenset(),
            hidden=frozenset({its_worker}),
            stopped=frozenset({finished, middle}),
        ),
        "other": _host(tmp_path / "other", "other", {_C: None}, frozenset()),
    }
    offline: set[str] = set()
    relays: dict[str, UserRelay] = {}

    async def peer(request: httpx.Request) -> httpx.Response:
        if request.url.host in offline:
            raise httpx.ConnectError("peer offline", request=request)
        routes = relays[request.url.host].routes()
        route = next(one for one in routes if one.path == request.url.path)
        status, body, _ = await route.handler(request.content)
        return httpx.Response(status, stream=httpx.ByteStream(body))

    async with httpx.AsyncClient(transport=httpx.MockTransport(peer)) as client:
        exchange = AgentMessagePeerExchange(client, lambda node: httpx.URL(f"https://{node}"))
        for node, one in hosts.items():
            relays[node] = UserRelay(one.api, exchange, frozenset(hosts))

        async def parents() -> dict[str, str | None]:
            status, body, _ = await relays["air"].live_roster(b"{}")
            assert status == 200
            return _parents(_ROSTER.validate_json(body)["agents"])

        answer = await hosts["mini"].api.local_roster(None)
        assert [row.agent for row in answer.agents] == [root]
        assert not {finished, its_worker} & {*named_agents((), answer.workers), *answer.parents}

        expected = {str(_A): str(_C), str(_C): None, str(root): None}
        assert await parents() == expected

        offline.add("mini")
        assert (await parents())[str(_A)] == str(_C)
        offline.clear()

        # A nesting changes, so it is not remembered the way a birth is.
        await hosts["mini"].nest(middle, root)
        assert await parents() == expected | {str(_A): str(root)}
        await hosts["mini"].nest(middle, None)
        assert await parents() == expected


async def test_a_parent_no_host_knows_is_asked_for_until_every_host_has_answered(
    tmp_path: Path,
) -> None:
    lost = UUID("0190d000-0000-7000-8000-000000000008")
    air = _host(tmp_path / "air", "air", {_A: None}, frozenset())
    mini = _host(tmp_path / "mini", "mini", {_B: None}, frozenset())
    asked: list[float] = []
    failing = True

    async def peer(request: httpx.Request) -> httpx.Response:
        if request.url.path == USER_BIRTHS_PATH:
            asked.append(_SECONDS.validate_python(request.extensions["timeout"]["read"]))
            if failing:
                return httpx.Response(503)
        routes = relays["mini"].routes()
        route = next(one for one in routes if one.path == request.url.path)
        status, body, _ = await route.handler(request.content)
        return httpx.Response(status, stream=httpx.ByteStream(body))

    async with httpx.AsyncClient(transport=httpx.MockTransport(peer)) as client:
        exchange = AgentMessagePeerExchange(client, lambda node: httpx.URL(f"https://{node}"))
        hosts = frozenset({"air", "mini"})
        relays = {
            node: UserRelay(one.api, exchange, hosts)
            for node, one in (("air", air), ("mini", mini))
        }
        await air.nest(_A, lost)

        async def read() -> int:
            asked.clear()
            status, _, _ = await relays["air"].live_roster(b"{}")
            assert status == 200
            return len(asked)

        assert await read() == 1
        # The rounds after the roster get what is left of its deadline, not a new one.
        assert asked[0] < PULL_TIMEOUT_S
        failing = False
        assert await read() == 1
        assert await read() == 0


async def test_taking_a_nesting_off_returns_the_agent_to_where_it_was_born(tmp_path: Path) -> None:
    mini = _host(tmp_path / "mini", "mini", {_A: None, _B: None, _C: _A}, frozenset())

    await mini.nest(_C, _B)
    assert _parents(list((await _cluster_rows(mini)).values()))[str(_C)] == str(_B)

    await mini.nest(_C, None)
    assert _parents(list((await _cluster_rows(mini)).values()))[str(_C)] == str(_A)
    entry = mini.registry.entry(_C)
    assert entry is not None and (entry.parent, entry.nested_under) == (_A, None)
