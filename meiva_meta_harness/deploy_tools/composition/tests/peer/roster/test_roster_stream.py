"""The held Agent list stream between two real Hosts."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import cast, override
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.daemon.http_transport import IteratorBody
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    background,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import HostProcess
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    write_label,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.roster_changes import WatchedDict
from meiva_meta_harness.deploy_tools.composition.roster_streams import compose_roster_streams
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.user.roster_feed import RosterFeed
from meiva_meta_harness.fleet.user.roster_stream import RosterStreams
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_HERE, _THERE = "here", "there"
_MINE = UUID("0190a000-0000-7000-8000-000000000001")
_THEIRS = UUID("0190a000-0000-7000-8000-000000000002")
_NEW = UUID("0190a000-0000-7000-8000-000000000003")
_FRAME: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])


class _NoWake:
    def wake(self, agent: UUID) -> None:
        raise AssertionError(f"the list must not wake {agent}")


async def _unused(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("the list must not perform a user action")


class _Host:
    def __init__(self, home: Path, node: str, agent: UUID) -> None:
        local = HostLocalNode(
            home, home / "host.db", CLUSTER, frozenset({_HERE, _THERE}), node, False, 2, Lock()
        )
        self.writes = HostLocalWrites(local, lambda _principal, _agent: False, _NoWake())
        self.roster: dict[UUID, Harness] = WatchedDict(self.writes.changes.mark)
        self.api = self.new_api()
        self.add(agent)
        self.feed = RosterFeed(
            self.api, self.writes.changes, lambda: datetime.now(UTC), None, coalesce_s=0.01
        )

    def new_api(self) -> HostLocalAPI:
        """One that has read no database yet."""
        activity = UserActivity(
            self.writes,
            self.roster,
            lambda _agent: None,
            background(),
            {},
            {},
            running_turn_id=lambda _agent: None,
        )
        return HostLocalAPI(
            writes=self.writes,
            apply=_unused,
            local_agents=lambda: tuple(self.roster),
            activity=activity.read,
            activities=activity.read_many,
            records=activity.records_of,
            local_children=activity.children,
        )

    def add(self, agent: UUID) -> None:
        home = self.writes.node.agent_state_dir
        (home / str(agent)).mkdir()
        self.writes.activate(agent)
        record_hosted(self.writes.node.host_db, agent)
        self.roster[agent] = Harness.MEIVA

    def rename(self, agent: UUID, label: str) -> None:
        database = self.writes.node.agent_state_dir / str(agent) / "agent.db"
        with AGENT_DB.write(database, timeout_s=1, darwin=False) as conn:
            _ = write_label(conn, label)

    async def assert_current(self) -> None:
        """What the feed holds is what a fresh read gives: no change went unheard."""
        assert self.feed.part is not None
        assert self.feed.part.snapshot == (await self.new_api().read_roster())[0]


async def test_schedule_changes_without_a_database_write(tmp_path: Path) -> None:
    host = _Host(tmp_path.resolve(), _HERE, _MINE)
    initial = await host.feed.compute()
    host.writes.changes.mark()
    assert (await host.feed.compute()).schedules == initial.schedules
    host.writes.changes.mark_schedule_runtime()
    assert (await host.feed.compute()).schedules != initial.schedules


async def test_every_database_is_read_before_the_first_list(tmp_path: Path) -> None:
    host = _Host(tmp_path.resolve(), _HERE, _MINE)
    host.add(_NEW)
    process = SimpleNamespace(clock=system_clock(), image=SimpleNamespace(sha=None))
    async with AsyncExitStack() as listeners:
        _ = await compose_roster_streams(
            listeners,
            (_MINE, _NEW),
            host.api,
            None,
            lambda: None,
            cast("HostProcess", process),
            tuple,
        )
        for agent in (_MINE, _NEW):
            (host.writes.node.agent_state_dir / str(agent) / "agent.db").chmod(0)
        listed = (await host.api.read_roster())[0].agents
    assert {row.agent for row in listed} == {_MINE, _NEW}


class _Cuttable(httpx.AsyncByteStream):
    def __init__(self, body: IteratorBody, cut: asyncio.Event, hushed: asyncio.Event) -> None:
        self._body, self._cut, self._hushed = body, cut, hushed

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        cut = asyncio.ensure_future(self._cut.wait())
        try:
            while True:
                chunk = asyncio.ensure_future(anext(self._body.chunks))
                _ = await asyncio.wait((chunk, cut), return_when=asyncio.FIRST_COMPLETED)
                if cut.done():
                    _ = chunk.cancel()
                    _ = await asyncio.wait((chunk,))
                    raise httpx.ReadError("the Host went away")
                if self._hushed.is_set():
                    # Asleep or off the network: the connection stays, nothing more comes.
                    _ = await asyncio.Event().wait()
                yield chunk.result()
        finally:
            _ = cut.cancel()

    @override
    async def aclose(self) -> None:
        await self._body.close()


class _Network:
    """Carries the peer stream of one Host to the other, and can take that one off the network."""

    def __init__(self) -> None:
        self.offline = False
        self.cut = asyncio.Event()
        self.hushed = asyncio.Event()
        self.opened = 0
        self.open = 0
        self.far: RosterStreams | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.offline or self.hushed.is_set():
            raise httpx.ConnectError("no route", request=request)
        assert self.far is not None
        answer = await self.far.receive(request.content)
        status, body = answer[0], answer[1]
        assert status == 200 and isinstance(body, IteratorBody)
        self.opened += 1
        self.open += 1

        async def close() -> None:
            self.open -= 1
            await body.close()

        return httpx.Response(
            200, stream=_Cuttable(IteratorBody(body.chunks, close), self.cut, self.hushed)
        )

    def unplug(self) -> None:
        self.offline = True
        self.cut.set()

    def plug_in(self) -> None:
        self.offline = False
        self.cut = asyncio.Event()


class _Page:
    """What a page makes of the frames it received."""

    def __init__(self, frames: AsyncIterator[bytes]) -> None:
        self.frames = frames
        self.rows: dict[str, dict[str, object]] = {}
        self.unavailable: object = []
        self.resets: list[set[str]] = []

    async def until(self, met: Callable[[], bool]) -> None:
        async with asyncio.timeout(10):
            while not met():
                frame = _FRAME.validate_json((await anext(self.frames)).removeprefix(b"data: "))
                if frame["type"] != "roster":
                    continue
                if frame["reset"]:
                    self.rows = {}
                for agent in TypeAdapter(list[str]).validate_python(frame["removed"]):
                    del self.rows[agent]
                for row in TypeAdapter(list[dict[str, object]]).validate_python(frame["agents"]):
                    self.rows[str(row["agent"])] = row
                if frame["reset"]:
                    self.resets.append(set(self.rows))
                self.unavailable = frame["unavailable_hosts"]
                # A Host whose rows are missing is named: either not answered yet or unreachable.
                named = TypeAdapter(list[str]).validate_python(
                    [*frame["unavailable_hosts"], *frame["pending_hosts"]]
                    if isinstance(frame["unavailable_hosts"], list)
                    and isinstance(frame["pending_hosts"], list)
                    else []
                )
                assert str(_THEIRS) in self.rows or _THERE in named

    def has(self, *agents: UUID) -> bool:
        return set(self.rows) == {str(agent) for agent in agents}

    def label(self, agent: UUID) -> object:
        return self.rows.get(str(agent), {}).get("label")


@asynccontextmanager
async def _fleet(
    tmp_path: Path, *, heartbeat_s: float = 10.0, silence_s: float = 25.0
) -> AsyncGenerator[tuple[_Host, _Host, RosterStreams, _Network]]:
    network = _Network()
    hosts: list[_Host] = []
    async with AsyncExitStack() as stack:
        for node, agent in ((_HERE, _MINE), (_THERE, _THEIRS)):
            home = tmp_path.resolve() / node
            home.mkdir()
            host = _Host(home, node, agent)
            _ = stack.enter_context(host.writes.changes.hear_commits(home))
            hosts.append(host)
        here, there = hosts
        relay = UserRelay(
            here.api,
            exchange=AgentMessagePeerExchange(
                lambda node: httpx.URL(f"http://{node}"), transport=httpx.MockTransport(network)
            ),
            peer_nodes=frozenset({_THERE}),
        )
        network.far = RosterStreams(
            there.feed, None, lambda: None, linger_s=0, heartbeat_s=heartbeat_s
        )
        streams = RosterStreams(here.feed, relay, lambda: None, linger_s=0, silence_s=silence_s)
        _ = stack.callback(streams.close)
        yield here, there, streams, network


async def test_changes_are_pushed_and_an_unreachable_host_leaves_until_it_returns(
    tmp_path: Path,
) -> None:
    async with _fleet(tmp_path) as (here, there, streams, network):
        async with streams.open(None) as frames:
            page = _Page(frames)
            await page.until(lambda: page.has(_MINE, _THEIRS))

            # A commit on the other Host, and a change that lives in memory only.
            there.rename(_THEIRS, "Renamed")
            await page.until(lambda: page.label(_THEIRS) == "Renamed")
            here.add(_NEW)
            await page.until(lambda: page.has(_MINE, _THEIRS, _NEW))
            await here.assert_current()
            await there.assert_current()

            network.unplug()
            await page.until(lambda: page.has(_MINE, _NEW) and page.unavailable == [_THERE])
            here.rename(_MINE, "Still live")
            await page.until(lambda: page.label(_MINE) == "Still live")

            there.rename(_THEIRS, "Changed while away")
            network.plug_in()
            await page.until(lambda: page.label(_THEIRS) == "Changed while away")
            assert page.unavailable == []

        # A new page gets everything again.
        async with streams.open(None) as frames:
            page = _Page(frames)
            await page.until(lambda: page.has(_MINE, _THEIRS, _NEW))
            assert page.resets


async def test_a_host_that_says_nothing_more_leaves_the_list(tmp_path: Path) -> None:
    async with (
        _fleet(tmp_path, heartbeat_s=0.05, silence_s=0.5) as (_here, _there, streams, network),
        streams.open(None) as frames,
    ):
        page = _Page(frames)
        await page.until(lambda: page.has(_MINE, _THEIRS))
        # Pings alone keep a quiet Host listed for longer than the limit.
        await asyncio.sleep(1)
        assert not streams.silent
        network.hushed.set()
        await page.until(lambda: page.has(_MINE) and page.unavailable == [_THERE])


async def test_pages_share_the_peer_streams_and_the_last_one_ends_them(tmp_path: Path) -> None:
    async with _fleet(tmp_path) as (_here, _there, streams, network):
        async with streams.open(None) as frames:
            first = _Page(frames)
            await first.until(lambda: first.has(_MINE, _THEIRS))
            async with streams.open(None) as other:
                second = _Page(other)
                await second.until(lambda: second.has(_MINE, _THEIRS))
            assert (network.opened, network.open) == (1, 1)
        async with asyncio.timeout(10):
            while network.open:
                await asyncio.sleep(0.01)
        assert streams.feed.part is None


async def test_an_idle_stream_reads_nothing_again(tmp_path: Path) -> None:
    async with (
        _fleet(tmp_path) as (here, there, streams, _network),
        streams.open(None) as frames,
    ):
        page = _Page(frames)
        await page.until(lambda: page.has(_MINE, _THEIRS))
        await asyncio.sleep(0.2)
        seen = here.writes.changes.seq, there.writes.changes.seq
        await asyncio.sleep(0.3)
        # Reading the list commits nothing, or it would feed itself.
        assert (here.writes.changes.seq, there.writes.changes.seq) == seen
