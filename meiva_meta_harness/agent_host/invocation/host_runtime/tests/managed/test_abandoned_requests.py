"""A caller can go away at any point. What it had committed is still carried out, once."""

import asyncio
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from itertools import count
from pathlib import Path
from sqlite3 import IntegrityError
from threading import Event, Lock
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.harness.arp.events import InputInContext, TurnFaulted
from base.clock.tests.fakes import system_clock
from meiva.support.host_sdk import RestartSelf
from meiva_meta_harness.agent_host.invocation.completion import to_its_end
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.host_local import AuthorityState, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    HarnessRestartTarget,
    PendingHarnessRestart,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig, HostConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    RuntimeHarnesses,
    RuntimeStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.harness_restart import (
    HarnessRestarts,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.lane_records import (
    LaneRecords,
    StoppedTurn,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import fixture_host
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    ScriptedDriver,
    ScriptedSession,
    inbound_request,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import combined_input_key
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import OpenTurn, read_open_turn
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB


@dataclass
class _Gate:
    """Holds a worker thread right after a commit, until the test lets it go on."""

    armed: bool = False
    reached: Event = field(default_factory=Event)
    released: Event = field(default_factory=Event)

    def hold(self) -> None:
        if self.armed:
            self.armed = False
            self.reached.set()
            assert self.released.wait(5)


async def _abandon(request: Coroutine[object, object, object], gate: _Gate) -> None:
    """Cancel `request` while its commit is done and its caller has not heard of it."""
    gate.armed = True
    asking = asyncio.create_task(request)
    assert await asyncio.to_thread(gate.reached.wait, 5)
    _ = asking.cancel()
    await asyncio.sleep(0)
    gate.released.set()
    with pytest.raises(asyncio.CancelledError):
        await asking


@dataclass
class _LaneWaker:
    """Wakes the lane from any thread, after `gate`."""

    gate: _Gate
    loop: asyncio.AbstractEventLoop
    lane: asyncio.Event = field(default_factory=asyncio.Event)

    def wake(self, agent: UUID) -> None:
        assert agent == AGENT
        self.gate.hold()
        _ = self.loop.call_soon_threadsafe(self.lane.set)


@dataclass
class _Running:
    delivery: DeliveryService
    session: ScriptedSession
    writes: HostLocalWrites
    gate: _Gate
    timeline: list[UUID]


@asynccontextmanager
async def _running_turn(directory: Path) -> AsyncGenerator[_Running]:
    """A lane whose session runs the turn `selection-0` of input 1."""
    gate, session, selections = _Gate(), ScriptedSession(), count()
    waker = _LaneWaker(gate, asyncio.get_running_loop())
    writes, timeline = replace(fixture_host(directory), waker=waker), list[UUID]()
    delivery = DeliveryService(
        writes,
        system_clock(),
        ScriptedDriver(session),
        mint_selection=lambda: f"selection-{next(selections)}",
        timeline_changed=timeline.append,
    )
    stop = asyncio.Event()
    _ = writes.accept(inbound_request("Root", InboxDelivery.QUEUE))
    lane = asyncio.create_task(delivery.run_inbox(AGENT, waker.lane, stop))
    try:
        async with asyncio.timeout(5):
            # The start of the turn is announced once its record is written.
            while not timeline:
                await asyncio.sleep(0.01)
        assert _open_inputs(writes) == (1,)
        yield _Running(delivery, session, writes, gate, timeline)
    finally:
        # The lane may be handing a message to the turn that followed a stopped one.
        session.release_write.set()
        stop.set()
        waker.lane.set()
        await asyncio.wait_for(lane, 5)


def _open_inputs(writes: HostLocalWrites) -> tuple[int, ...] | None:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_open_turn(conn)
    return None if turn is None else turn.inbox_ids


_STOP = InboundRequest(
    AGENT,
    OriginPrincipal("agent:peer"),
    OperationKey("stop"),
    InboxKind.PEER,
    "Do something else",
)


async def test_a_stop_whose_caller_went_away_still_stops_the_turn_once(tmp_path: Path) -> None:
    async with _running_turn(tmp_path) as host:

        async def interrupt() -> tuple[bool, int | None]:
            return await host.delivery.interrupt_with_reason(
                _STOP, selected="selection-0", authorize=lambda _state: None
            )

        await _abandon(interrupt(), host.gate)
        assert await asyncio.wait_for(host.session.interrupted.get(), 5) == "input"
        # The caller asks again with the same key and gets the same answer.
        assert await interrupt() == (True, 1)
        assert host.session.interrupted.empty()


async def test_a_stop_does_not_wait_for_an_input_the_provider_is_slow_to_take(
    tmp_path: Path,
) -> None:
    async with _running_turn(tmp_path) as host:
        _ = host.writes.accept(inbound_request("More", InboxDelivery.STEER))
        try:
            _ = await asyncio.wait_for(host.session.writing.wait(), 5)
            await _abandon(
                host.delivery.interrupt_with_reason(
                    _STOP, selected="selection-0", authorize=lambda _state: None
                ),
                host.gate,
            )
            assert await asyncio.wait_for(host.session.interrupted.get(), 5) == "input"
        finally:
            host.session.release_write.set()


async def test_a_message_the_turn_read_after_the_stop_is_not_stopped_with_it(
    tmp_path: Path,
) -> None:
    async with _running_turn(tmp_path) as host:
        late = host.writes.accept(inbound_request("More", InboxDelivery.STEER)).receipt.inbox_id
        try:
            _ = await asyncio.wait_for(host.session.writing.wait(), 5)
            host.gate.armed = True
            asking = asyncio.create_task(
                host.delivery.interrupt_with_reason(
                    _STOP, selected="selection-0", authorize=lambda _state: None
                )
            )
            assert await asyncio.to_thread(host.gate.reached.wait, 5)
            # The stop is committed, and the lane has not heard of it.
            key = combined_input_key(AGENT, [late])
            host.session.stream.put_nowait(InputInContext(key, "input", 1))
            async with asyncio.timeout(5):
                while late not in host.delivery.running_inputs(AGENT):
                    await asyncio.sleep(0.01)
            host.gate.released.set()
            assert await asking == (True, 1)
            assert await asyncio.wait_for(host.session.interrupted.get(), 5) == "input"
        finally:
            host.session.release_write.set()
        offered = await LaneRecords(host.writes, system_clock().now).new_inputs(AGENT, 0)
        assert [fact.content for fact in offered.open] == ["More", "Do something else"]


async def test_a_message_whose_sender_went_away_reaches_the_timeline(tmp_path: Path) -> None:
    async with _running_turn(tmp_path) as host:
        before = len(host.timeline)
        # It stops nothing, so no event of the turn announces it instead.
        await _abandon(
            host.delivery.interrupt_with_reason(
                inbound_request("Later", InboxDelivery.QUEUE),
                selected=None,
                authorize=lambda _state: None,
            ),
            host.gate,
        )
        assert host.timeline[before:] == [AGENT]


async def test_a_message_and_the_stop_it_asks_for_are_one_commit(tmp_path: Path) -> None:
    async with _running_turn(tmp_path) as host:
        host.gate.armed = True
        asking = asyncio.create_task(
            host.delivery.interrupt_with_reason(
                _STOP, selected="selection-0", authorize=lambda _state: None
            )
        )
        assert await asyncio.to_thread(host.gate.reached.wait, 5)
        # A Host that dies here leaves this to the next one.
        with host.writes.read_agent(AGENT) as conn:
            turn = read_open_turn(conn)
        host.gate.released.set()
        assert turn is not None and turn.inbox_ids == ()
        assert await asking == (True, 1)


async def test_a_step_asked_before_a_stop_does_not_bring_its_inputs_back(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    records = LaneRecords(writes, system_clock().now)
    running = OpenTurn("codex", None, "turn", None, None, inbox_ids=(1,))
    await records.open_turn(AGENT, running)
    _ = await records.accept_interrupt(
        _STOP, lambda: StoppedTurn("selection", (1,), "turn"), authorize=lambda _state: None
    )
    await records.open_turn(AGENT, running)
    assert _open_inputs(writes) == ()

    following = replace(running, provider_turn_id="next", inbox_ids=(2,))
    await records.open_turn(AGENT, following)
    assert _open_inputs(writes) == (2,)


async def test_a_stop_that_was_not_saved_is_not_confirmed(tmp_path: Path) -> None:
    async with _running_turn(tmp_path) as host:
        with host.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = conn.execute(
                "CREATE TRIGGER refused BEFORE UPDATE ON host_open_turn WHEN NEW.inbox_ids = '[]' "
                "BEGIN SELECT RAISE(ABORT, 'the disk refused'); END"
            )
        with pytest.raises(IntegrityError, match="the disk refused"):
            _ = await host.delivery.request_cancel(AGENT, turn_id="selection-0")
        assert await asyncio.wait_for(host.session.interrupted.get(), 5) == "input"


async def test_a_stop_does_not_reopen_a_turn_that_ends_at_the_same_time(tmp_path: Path) -> None:
    loop = asyncio.get_running_loop()
    async with _running_turn(tmp_path) as host:
        ending = Event()

        def task[T](
            loop: asyncio.AbstractEventLoop, work: Coroutine[object, object, T], **options: object
        ) -> asyncio.Task[T]:
            # The end of the turn arrives just before the task that stops it runs.
            if ending.is_set():
                ending.clear()
                host.session.stream.put_nowait(TurnFaulted("input", "Done"))
            return asyncio.Task(work, loop=loop, **options)  # pyright: ignore[reportArgumentType]

        def authorize(_state: AuthorityState) -> None:
            ending.set()

        loop.set_task_factory(task)
        try:
            _ = await host.delivery.request_cancel(
                AGENT, turn_id="selection-0", authorize=authorize
            )
        finally:
            loop.set_task_factory(None)
        async with asyncio.timeout(5):
            while host.delivery.running_turn_id(AGENT) is not None:
                await asyncio.sleep(0)
        # A later step: everything asked before it is written.
        _ = await host.delivery.request_cancel(AGENT, turn_id="selection-0")
        assert host.session.interrupted.empty()
        assert _open_inputs(host.writes) is None


@dataclass
class _CommitGate:
    """The Host's `commit_gate`; it holds the step that saved an Agent's runtime."""

    gate: _Gate
    database: Path
    lock: Lock = field(default_factory=Lock)

    def __enter__(self) -> None:
        _ = self.lock.acquire()

    def __exit__(self, *_error: object) -> None:
        self.lock.release()
        if self.gate.armed and self._saved():
            self.gate.hold()

    def _saved(self) -> bool:
        with RUNTIME_OVERRIDES_DB.read(self.database, timeout_s=5) as conn:
            return conn.execute("SELECT 1 FROM host_runtime_overrides").fetchone() is not None


def _claude_agent(tmp_path: Path, gate: _Gate) -> RuntimeHarnesses:
    clock, writes = system_clock(), fixture_host(tmp_path)
    database = writes.node.host_db.with_name("runtime-overrides.sqlite3")
    writes = replace(writes, node=replace(writes.node, commit_gate=_CommitGate(gate, database)))
    executable = tmp_path / "never-launched"
    entry = AgentConfig(
        agent=AGENT,
        host_node=writes.node.local_node,
        workspace=tmp_path,
        activate=True,
        harness=Harness.CLAUDE_CODE,
    )
    config = HostConfig(
        node=writes.node.local_node,
        cluster=writes.node.cluster_id,
        agents=[entry],
        claude=executable,
        codex=executable,
        port=1,
    )

    def settings(entry: AgentConfig) -> HostHarnessConfig:
        return HostHarnessConfig(
            entry.harness,
            tmp_path,
            {"HOME": str(tmp_path)},
            executable,
            tmp_path,
            meiva_home=tmp_path,
            settings=prompt_settings(),
            model=entry.model,
        )

    def adapter(profiles: dict[UUID, HostHarnessConfig]) -> HostHarnessAdapter:
        return HostHarnessAdapter(
            profiles, writes, clock=clock, input_context=input_context(writes, clock)
        )

    profiles = {AGENT: settings(entry)}
    return RuntimeHarnesses(
        RuntimeStore(writes, config),
        adapter(profiles),
        profiles,
        settings,
        lambda changed: adapter(dict(changed)),
        clock,
    )


async def test_a_switch_whose_caller_went_away_is_published(tmp_path: Path) -> None:
    gate, told = _Gate(), list[UUID]()
    harnesses = _claude_agent(tmp_path, gate)
    harnesses.notify_handoff = told.append
    roster = {AGENT: Harness.CLAUDE_CODE}
    request = f'{{"agent": "{AGENT}", "override": {{"harness": "codex", "model": "m"}}}}'

    await _abandon(harnesses.route(request.encode(), roster, {}), gate)

    assert harnesses.active_harness(AGENT) is Harness.CODEX
    assert roster == {AGENT: Harness.CODEX}
    assert harnesses.settings[AGENT].harness is Harness.CODEX
    assert told == [AGENT]


async def test_a_queued_restart_whose_caller_went_away_wakes_the_agent(tmp_path: Path) -> None:
    gate, told = _Gate(), list[UUID]()
    harnesses = _claude_agent(tmp_path, gate)

    async def check(_agent: UUID, target: HarnessRestartTarget) -> HarnessRestartTarget:
        return target

    async def switch(_agent: UUID, _restart: PendingHarnessRestart) -> bool:
        raise AssertionError("The Agent has not reached the end of its turn")

    restarts = HarnessRestarts(
        check=check,
        switch=switch,
        pending=harnesses.store.pending,
        queue_restart=harnesses.queue_restart,
        current=harnesses.active_harness,
        notify=told.append,
        clock=system_clock().now,
    )
    request = RestartSelf.model_validate(
        {
            "message": "Continue with the task",
            "config_overlay": {"harness": Harness.CODEX, "llm_model": "m"},
        }
    )

    await _abandon(restarts.request_restart(AGENT, request), gate)

    assert harnesses.store.pending(AGENT) is not None
    assert told == [AGENT]


async def test_work_reaches_its_end_however_often_its_caller_is_cancelled() -> None:
    begun, go_on, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def work() -> None:
        begun.set()
        _ = await go_on.wait()
        done.set()

    caller = asyncio.create_task(to_its_end(work()))
    _ = await begun.wait()
    for _ in range(3):
        _ = caller.cancel()
        await asyncio.sleep(0)
    assert not caller.done()
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert done.is_set()
