"""Whether an Agent is busy is one answer on every surface, counting every Host."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
    background,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    ReadStatus,
    StatusResult,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_calls import (
    LocalAgentCalls,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
)
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.fleet.user.user_wire import USER_ROSTER_PATH, USER_SUBTREE_PATH

_PARENT = UUID("0190c000-0000-7000-8000-000000000001")
_CHILD = UUID("0190c000-0000-7000-8000-000000000002")
_GRANDCHILD = UUID("0190c000-0000-7000-8000-000000000003")


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


async def _unused_apply(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("liveness reads must stay read-only")


def _host(
    home: Path,
    node: str,
    agents: tuple[UUID, ...],
    workers: dict[UUID, WorkerIdentity],
    running: frozenset[UUID] = frozenset(),
) -> tuple[HostLocalWrites, HostLocalAPI]:
    home.mkdir()
    writes = HostLocalWrites(
        HostLocalNode(
            home,
            home / "host.db",
            CLUSTER,
            frozenset({"mini", "air", "vps"}),
            node,
            False,
            2,
            Lock(),
        ),
        lambda _principal, _agent: True,
        _NoWake(),
    )
    for agent in agents:
        (home / str(agent)).mkdir()
        writes.activate(agent)
        record_local(writes.node.host_db, node, agent)
    activity = UserActivity(
        writes,
        dict.fromkeys(agents, Harness.CLAUDE_CODE),
        lambda _agent: None,
        background(),
        {},
        workers,
        lambda _agents: {},
        running_turn_id=lambda agent: "turn" if agent in running else None,
    )
    return writes, HostLocalAPI(
        writes=writes,
        apply=_unused_apply,
        local_agents=lambda: agents,
        activity=activity.read,
        local_children=activity.children,
        workers=workers,
    )


def _child_of(parent: UUID) -> WorkerIdentity:
    return WorkerIdentity(parent, "Child", True, "model")


@asynccontextmanager
async def _cluster(
    tmp_path: Path,
    *,
    running: frozenset[UUID] = frozenset({_GRANDCHILD}),
    offline: Callable[[], bool] = lambda: False,
    silent: bool = False,
    asked: list[str] | None = None,
) -> AsyncGenerator[tuple[HostLocalWrites, UserRelay]]:
    """`mini` hosts a parent and grandchild; `air` hosts the child between them.

    `offline` refuses `air`'s connection; `silent` adds `vps`, a peer that never answers.
    """
    writes, mini = _host(
        tmp_path / "mini",
        "mini",
        (_PARENT, _GRANDCHILD),
        {_GRANDCHILD: _child_of(_CHILD)},
        running=running,
    )
    _, air = _host(
        tmp_path / "air", "air", (_CHILD,), {_CHILD: _child_of(_PARENT)}, running=running
    )
    remote = UserRelay(air, exchange=None)

    async def peer(request: httpx.Request) -> httpx.Response:
        if asked is not None:
            asked.append(request.url.host.removesuffix(".local"))
        if request.url.host == "vps.local":
            _ = await asyncio.Event().wait()
        if offline():
            raise httpx.ConnectError("peer offline", request=request)
        handlers = {
            USER_ROSTER_PATH: remote.receive_roster,
            USER_SUBTREE_PATH: remote.receive_subtree,
        }
        status, body, content_type = await handlers[request.url.path](request.content)
        return httpx.Response(status, content=body, headers={"Content-Type": content_type})

    peers = frozenset({"air", "vps"} if silent else {"air"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(peer)) as client:
        exchange = AgentMessagePeerExchange(client, lambda node: httpx.URL(f"https://{node}.local"))
        yield writes, UserRelay(mini, exchange, peers)


async def _roster(relay: UserRelay) -> tuple[dict[str, object], object]:
    status, body, _ = await relay.live_roster(b"{}")
    assert status == 200
    payload = TypeAdapter(dict[str, object]).validate_json(body)
    rows = TypeAdapter(list[dict[str, object]]).validate_python(payload["agents"])
    return {str(row["agent"]): row["liveness"] for row in rows}, payload["unavailable_hosts"]


async def _status(writes: HostLocalWrites, relay: UserRelay, agent: UUID) -> object:
    async def not_attached(_agent: UUID, _authorize: object) -> None:
        return None

    calls = LocalAgentCalls(
        writes, RecordedTurns(), not_attached, None, read_liveness=relay.agent_liveness
    )
    return await calls.execute(agent, ReadStatus(), OriginPrincipal("user"))


async def test_a_running_descendant_across_hosts_is_busy_for_status_and_roster(
    tmp_path: Path,
) -> None:
    async with _cluster(tmp_path) as (writes, relay):
        assert await _status(writes, relay, _PARENT) == StatusResult(
            status="idling", working=False, active=True, liveness="active"
        )
        states, unavailable = await _roster(relay)
        assert (states[str(_PARENT)], unavailable) == ("active", [])


async def test_an_unreachable_host_is_named_and_changes_no_state(tmp_path: Path) -> None:
    async with _cluster(tmp_path, offline=lambda: True) as (writes, relay):
        assert await _status(writes, relay, _PARENT) == StatusResult(
            status="idling",
            working=False,
            active=False,
            liveness="idle",
            unavailable_hosts=("air",),
        )
        states, unavailable = await _roster(relay)
        assert (states[str(_PARENT)], states[str(_GRANDCHILD)], unavailable) == (
            "idle",
            "working",
            ["air"],
        )


async def test_a_silent_host_keeps_its_agents_listed_without_activity(tmp_path: Path) -> None:
    offline = False
    async with _cluster(tmp_path, running=frozenset({_CHILD}), offline=lambda: offline) as (
        _,
        relay,
    ):
        states, _ = await _roster(relay)
        assert (states[str(_PARENT)], states[str(_CHILD)]) == ("active", "working")

        offline = True
        for _ in range(2):
            states, unavailable = await _roster(relay)
            # Its parent no longer counts work nobody can confirm.
            assert (states[str(_PARENT)], states[str(_CHILD)]) == ("idle", "unavailable")
            assert unavailable == ["air"]

        offline = False
        states, unavailable = await _roster(relay)
        assert (states[str(_CHILD)], unavailable) == ("working", [])


async def test_an_agent_known_to_be_busy_asks_no_peer(tmp_path: Path) -> None:
    asked: list[str] = []
    async with _cluster(tmp_path, silent=True, asked=asked) as (_, relay):
        known = await relay.agent_liveness(_GRANDCHILD)
        assert (known.derived.state, known.unavailable_hosts) == ("working", ())
    assert asked == []


async def test_a_silent_peer_is_asked_once_and_the_others_are_still_read(tmp_path: Path) -> None:
    asked: list[str] = []
    async with _cluster(tmp_path, running=frozenset(), silent=True, asked=asked) as (
        writes,
        relay,
    ):
        started = asyncio.get_running_loop().time()
        assert await _status(writes, relay, _PARENT) == StatusResult(
            status="idling",
            working=False,
            active=False,
            liveness="idle",
            unavailable_hosts=("vps",),
        )
        assert asyncio.get_running_loop().time() - started < 2.5
    # Three generations take three rounds; only the first waits for the silent peer.
    assert sorted(asked) == ["air", "air", "air", "vps"]


async def test_a_silent_peer_does_not_hide_a_busy_descendant(tmp_path: Path) -> None:
    async with _cluster(tmp_path, silent=True) as (writes, relay):
        assert await _status(writes, relay, _PARENT) == StatusResult(
            status="idling",
            working=False,
            active=True,
            liveness="active",
            unavailable_hosts=("vps",),
        )
