"""Claims between several hosts: each has its own database and answers over the peer exchange."""

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from mmhr.agent_host.invocation.host_runtime.host_db import ensure_host_db
from mmhr.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    CLAIM_TTL_S,
    FleetAliasError,
    FleetAliasStore,
)
from mmhr.fleet.agents.agent_message_http import AgentMessagePeerExchange
from mmhr.fleet.aliases import FleetAliasSync


def _agent(index: int) -> UUID:
    return UUID(f"0190a000-0000-7000-8000-{index:012x}")


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class _Fleet:
    """Hosts that reach each other unless named in `down` or `deaf`."""

    def __init__(self, root: Path, *names: str) -> None:
        self.clock = _Clock()
        self.down: set[str] = set()
        # (host, request kind) pairs the network loses.
        self.deaf: set[tuple[str, str]] = set()
        self.unnamed: dict[str, list[UUID]] = {name: [] for name in names}
        self._transport = httpx.MockTransport(self._handle)
        self.hosts = {name: self._host(root, name, names) for name in names}

    def _host(self, root: Path, name: str, names: Sequence[str]) -> FleetAliasSync:
        database = ensure_host_db(root / name)
        store = FleetAliasStore(database, name, darwin=False, timeout_s=5, clock=self.clock)

        async def unnamed() -> list[UUID]:
            return [agent for agent in self.unnamed[name] if store.alias(agent) is None]

        return FleetAliasSync(
            store,
            exchange=AgentMessagePeerExchange(
                lambda node: httpx.URL(f"http://{node}"), transport=self._transport
            ),
            peers=frozenset(names) - {name},
            unnamed=unnamed,
            new_claim_id=lambda: uuid4().hex,
        )

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        node = request.url.host
        payload = object_of(json.loads, request.content)
        assert is_object_dict(payload) and isinstance(payload["kind"], str)
        kind = payload["kind"]
        if node in self.down or (node, kind) in self.deaf:
            raise httpx.ConnectError("unreachable", request=request)
        status, body, content_type = await self.hosts[node].receive(request.content)
        return httpx.Response(status, content=body, headers={"content-type": content_type})

    def tables(self) -> list[tuple[dict[UUID, int], dict[UUID, int]]]:
        return [host.store.snapshot() for host in self.hosts.values()]


async def test_a_claim_reaches_every_host(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, "air", "mini", "studio")

    assert await fleet.hosts["mini"].claim_alias(_agent(1)) == 1
    assert await fleet.hosts["air"].claim_alias(_agent(2)) == 2
    assert await fleet.hosts["studio"].claim_alias(_agent(1)) == 1

    assert fleet.tables() == [({_agent(1): 1, _agent(2): 2}, {})] * 3


async def test_a_claim_refuses_a_peer_alias_that_conflicts_with_the_local_table(
    tmp_path: Path,
) -> None:
    fleet = _Fleet(tmp_path, "air", "mini")
    air, mini = fleet.hosts["air"], fleet.hosts["mini"]
    held, waiting = _agent(1), _agent(2)
    air.store.record({held: 1})
    mini.store.record({waiting: 1})

    with pytest.raises(FleetAliasError, match=r"mini.*conflicting.*alias"):
        _ = await air.claim_alias(waiting)

    assert air.store.agent(1) == held
    assert air.store.alias(waiting) is None
    assert mini.store.agent(1) == waiting


async def test_a_host_that_does_not_answer_fails_the_claim_and_nothing_is_held(
    tmp_path: Path,
) -> None:
    fleet = _Fleet(tmp_path, "air", "mini", "studio")
    fleet.down.add("studio")

    with pytest.raises(FleetAliasError, match="studio did not answer"):
        _ = await fleet.hosts["mini"].claim_alias(_agent(1))

    assert fleet.tables() == [({}, {})] * 3


async def test_a_reservation_lost_half_way_is_withdrawn_from_the_hosts_that_took_it(
    tmp_path: Path,
) -> None:
    fleet = _Fleet(tmp_path, "air", "mini", "studio")
    fleet.deaf.add(("studio", "reserve"))

    with pytest.raises(FleetAliasError, match="studio did not answer"):
        _ = await fleet.hosts["mini"].claim_alias(_agent(1))

    assert fleet.tables() == [({}, {})] * 3


async def test_a_withdrawal_that_is_lost_too_only_delays_the_alias(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, "air", "mini", "studio")
    fleet.deaf |= {("studio", "reserve"), ("air", "release")}
    with pytest.raises(FleetAliasError):
        _ = await fleet.hosts["mini"].claim_alias(_agent(1))
    fleet.deaf.clear()
    assert fleet.hosts["air"].store.snapshot() == ({}, {_agent(1): 1})

    # The number is still held, so another Agent takes the next one.
    assert await fleet.hosts["studio"].claim_alias(_agent(2)) == 2
    fleet.clock.now += CLAIM_TTL_S
    assert await fleet.hosts["studio"].claim_alias(_agent(3)) == 1


async def _claim_together(fleet: _Fleet, waiting: list[tuple[str, UUID]]) -> None:
    """Claim at once; a claim may fail, but the hosts never disagree or repeat an alias."""
    outcomes = await asyncio.gather(
        *(fleet.hosts[name].claim_alias(agent) for name, agent in waiting),
        return_exceptions=True,
    )
    failures = [item for item in outcomes if isinstance(item, BaseException)]
    assert all(isinstance(item, FleetAliasError) for item in failures)
    settled = [host.store.snapshot()[0] for host in fleet.hosts.values()]
    assert len({tuple(sorted(table.items())) for table in settled}) == 1
    assert len(set(settled[0].values())) == len(settled[0])


async def test_hosts_claiming_at_once_never_share_an_alias(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, "air", "mini", "studio")
    claims = [(name, _agent(index)) for index, name in enumerate(sorted(fleet.hosts) * 4)]
    waiting = list(claims)

    for _ in range(40):
        await _claim_together(fleet, waiting)
        settled = fleet.tables()[0][0]
        waiting = [claim for claim in waiting if claim[1] not in settled]
        if not waiting:
            break
        fleet.clock.now += CLAIM_TTL_S
        waiting = waiting[1:] + waiting[:1]

    # Whatever happened above, one claim at a time always succeeds.
    for name, agent in waiting:
        _ = await fleet.hosts[name].claim_alias(agent)
    (table, _reserved), *others = fleet.tables()
    assert {agent for _, agent in claims} <= table.keys()
    assert sorted(table.values()) == list(range(1, len(claims) + 1))
    assert all(other[0] == table for other in others)


async def test_a_round_copies_missed_aliases_and_names_the_waiting_agents(
    tmp_path: Path,
) -> None:
    fleet = _Fleet(tmp_path, "air", "mini")
    fleet.deaf.add(("air", "record"))
    assert await fleet.hosts["mini"].claim_alias(_agent(1)) == 1
    assert fleet.hosts["air"].store.alias(_agent(1)) is None
    fleet.deaf.clear()
    fleet.unnamed["air"].append(_agent(2))

    _ = await fleet.hosts["air"].sync()

    assert fleet.tables() == [({_agent(1): 1, _agent(2): 2}, {})] * 2


async def test_a_host_that_missed_another_waits_until_that_one_asks(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, "air", "mini", "studio")
    air, mini, studio = (fleet.hosts[name] for name in ("air", "mini", "studio"))
    fleet.down.add("studio")
    fleet.unnamed["air"].append(_agent(1))
    assert await air.sync() is None  # no timer to ask again
    with pytest.raises(FleetAliasError):
        _ = await air.claim_alias(_agent(1))
    stop = asyncio.Event()
    running = asyncio.create_task(air.run(stop, lambda: None))
    await asyncio.sleep(0.2)
    fleet.down.clear()

    # A Host that had answered asks: not a reason to try again.
    _ = await mini.sync()
    await asyncio.sleep(0.2)
    assert air.store.alias(_agent(1)) is None

    _ = await studio.sync()

    async with asyncio.timeout(10):
        while air.store.alias(_agent(1)) is None:
            await asyncio.sleep(0.01)
    stop.set()
    await running


async def test_a_host_alone_needs_no_one(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, "mini")

    assert await fleet.hosts["mini"].alias_at_birth(_agent(1)) == 1


async def test_hosts_configured_with_different_members_claim_nothing(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, "one", "two", "three")
    # `three` was added to the others' configuration, but `one` was never told.
    fleet.hosts["one"] = fleet._host(tmp_path, "one", ("one", "two"))

    with pytest.raises(FleetAliasError, match="one lacks three"):
        _ = await fleet.hosts["two"].claim_alias(_agent(1))
    with pytest.raises(FleetAliasError, match="one lacks three"):
        _ = await fleet.hosts["one"].claim_alias(_agent(1))

    assert fleet.tables() == [({}, {})] * 3
