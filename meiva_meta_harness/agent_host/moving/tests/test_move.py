"""A move succeeds completely, or leaves the Agent where it was, or says to run it again."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import override
from uuid import UUID

import psutil
import pytest
from pydantic import TypeAdapter

from base.clock import SYSTEM_TIMERS
from base.clock.tests.fakes import system_clock
from base.host.boundary.untyped import object_of
from base.host.env.processes import ProcessHomes
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva.support.host_sdk import AllocateShellSession
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    HostScheduleDatabases,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    RuntimePin,
    UserConfigure,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.host_shells import (
    HostShells,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    ShownLabels,
    write_label,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    NewSchedule,
    ScriptLaunch,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.engine import RunsNotEndedError
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import RunState, ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from meiva_meta_harness.agent_host.invocation.tests.delivery_fixture import wait_for
from meiva_meta_harness.agent_host.moving.contracts import (
    ActivateReply,
    ActivateRequest,
    Activation,
    CheckReply,
    CheckRequest,
)
from meiva_meta_harness.agent_host.moving.source import (
    MoveRefusedError,
    MoveUnfinishedError,
)
from meiva_meta_harness.agent_host.moving.target import TargetHost
from meiva_meta_harness.agent_host.transfer.manifest import Destination, Root
from meiva_meta_harness.agent_host.transfer.pack import PackItem, pack
from meiva_meta_harness.agent_host.transfer.tree import walk
from meiva_meta_harness.domain.inbox.host_write import AgentMovingError, NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB

from .move_hosts import Direct, Machine, two_hosts

_NOTICES = TypeAdapter(list[tuple[str]])
_PIDS = TypeAdapter(list[tuple[int]])
_BINDING = TypeAdapter(dict[str, object])


def _turn_status(machine: Machine, inbox_id: int) -> str | None:
    with AGENT_DB.read(machine.agent_db(), timeout_s=2) as conn:
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    return None if turn is None else turn.status.value


async def _answered(machine: Machine, text: str) -> None:
    inbox_id = machine.accept(text)
    await wait_for(
        lambda: _turn_status(machine, inbox_id) == "completed", f"{text!r} was not answered"
    )


def _notices(machine: Machine) -> list[str]:
    with AGENT_DB.read(machine.agent_db(), timeout_s=2) as conn:
        cursor = conn.execute("SELECT content FROM host_inbox WHERE kind = 'system_notice'")
        rows = _NOTICES.validate_python(object_of(cursor.fetchall), strict=True)
    return [content for (content,) in rows]


def _only_on(target: Machine, source: Machine, old_workspace: Path) -> AgentConfig:
    """The Agent's entry on `target`, after checking that `source` let go of it."""
    new = target.registry.entry(AGENT)
    assert new is not None and new.moving is None
    assert new.workspace == target.meiva_home / "spawned-workspaces" / str(AGENT)
    assert (new.workspace / "notes.txt").read_text() == "kept"
    assert (new.workspace / "latest").readlink() == Path("notes.txt")
    assert source.registry.entry(AGENT) is None
    assert not old_workspace.exists() and not source.agent_db().exists()
    assert list((source.home / "state" / "moved").iterdir())
    return new


async def test_the_agent_leaves_one_host_and_resumes_its_session_on_the_other(
    tmp_path: Path,
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before the move")
        # A number that `beta` never heard of.
        alpha.source.aliases.record({AGENT: 7})
        old = alpha.registry.entry(AGENT)
        assert old is not None
        _ = (old.workspace / "notes.txt").write_text("kept")
        (old.workspace / "latest").symlink_to("notes.txt")
        said: list[str] = []

        await alpha.source.move(AGENT, "beta", "more disk there", Direct(beta.target), said.append)

        new = _only_on(beta, alpha, old.workspace)
        assert beta.target.aliases.agent(7) == AGENT
        [notice] = _notices(beta)
        assert "more disk there" in notice and str(new.workspace) in notice
        # The provider's record is where the CLI looks for the new workspace, and it is resumed.
        assert "before the move" in beta.records(new.workspace)
        record = next((beta.home / "state" / "harness" / "sessions").iterdir())
        binding = _BINDING.validate_json(record.read_bytes())
        assert binding["cwd"] == str(new.workspace)
        await _answered(beta, "after the move")
        assert "after the move" in beta.records(new.workspace)


class _NoMessage:
    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None:
        raise AssertionError(f"{owner} is told {content!r}")

    def from_node(self, target: UUID, key: str, content: str) -> None:
        raise AssertionError(f"{target} is told {content!r}")


def _schedules(machine: Machine, now: datetime) -> HostScheduleEngine:
    workers = machine.workers
    engine = HostScheduleEngine(
        HostScheduleDatabases(machine.writes, lambda: tuple(workers.active)),
        _NoMessage(),
        ScriptLaunch(
            interpreter=Path(sys.executable),
            environ={"PATH": os.defpath},
            work_root=machine.home / "state" / "node-schedules",
            homes=ProcessHomes(machine.user_home, machine.home, machine.meiva_home),
            node=machine.name,
            sdk_socket=machine.home / "sdk.sock",
            agent_workspace=machine.registry.workspaces.__getitem__,
        ),
        lambda: now,
        timers=SYSTEM_TIMERS,
        process_control=SYSTEM_PROCESS_CONTROL,
    )
    engine.recover()
    workers.release_schedules = engine.release
    workers.reload_schedules = engine.reload
    return engine


def _script(now: datetime, text: str) -> NewSchedule:
    return NewSchedule(
        name="poll",
        description=None,
        trigger=ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=300),
        action="script",
        timeout_seconds=600,
        next_fire_at=now,
        created_by=f"agent:{AGENT}",
        script_text=text,
    )


async def test_a_script_schedule_goes_on_where_its_agent_moved(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    script = """
import time
from pathlib import Path

state = Path("state.txt")
rounds = int(state.read_text()) if state.exists() else 0
state.write_text(str(rounds + 1))
time.sleep(0 if rounds else 60)
"""
    async with two_hosts(tmp_path) as (alpha, beta):
        here = await asyncio.to_thread(_schedules, alpha, now)
        there = await asyncio.to_thread(_schedules, beta, now + timedelta(minutes=5))
        row = await asyncio.to_thread(
            here.create,
            AGENT,
            _script(now, script),
        )
        _ = await asyncio.to_thread(here.tick)
        [run] = here.runs(AGENT, row.id, limit=9)
        state = alpha.registry.workspaces[AGENT] / "schedules" / str(row.id) / "state.txt"
        await wait_for(state.is_file, "the script did not start")

        await alpha.source.move(AGENT, "beta", "more room", Direct(beta.target), lambda _line: None)

        assert not psutil.pid_exists(run.pgid)
        _ = await asyncio.to_thread(there.tick)

        def settled() -> bool:
            return there.runs(AGENT, row.id, limit=1)[0].state is RunState.SUCCEEDED

        async with asyncio.timeout(20):
            while not settled():
                _ = await asyncio.to_thread(there.tick)
                await asyncio.sleep(0.05)
        states = [each.state for each in there.runs(AGENT, row.id, limit=9)]
        assert states == [RunState.SUCCEEDED, RunState.INTERRUPTED]
        moved = beta.registry.workspaces[AGENT] / "schedules" / str(row.id) / "state.txt"
        assert moved.read_text() == "2"


async def test_a_schedule_fires_on_time_after_a_move_that_failed(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    async with two_hosts(tmp_path) as (alpha, beta):
        engine = await asyncio.to_thread(_schedules, alpha, now)
        _ = await asyncio.to_thread(engine.tick)
        row = await asyncio.to_thread(
            engine.create,
            AGENT,
            _script(now, "pass"),
        )
        with pytest.raises(ConnectionError):
            await alpha.source.move(
                AGENT, "beta", "why", Direct(beta.target, fail="receive"), lambda _: None
            )

        _ = await asyncio.to_thread(engine.tick)
        assert len(engine.runs(AGENT, row.id, limit=9)) == 1
        await asyncio.to_thread(engine.stop)


async def test_a_schedule_fires_on_time_where_its_agent_moved(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    async with two_hosts(tmp_path) as (alpha, beta):
        here = await asyncio.to_thread(_schedules, alpha, now)
        there = await asyncio.to_thread(_schedules, beta, now)
        # The target has read its schedules, and by itself reads them again in five minutes.
        _ = await asyncio.to_thread(there.tick)
        row = await asyncio.to_thread(here.create, AGENT, _script(now, "pass"))

        await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)

        _ = await asyncio.to_thread(there.tick)
        assert len(there.runs(AGENT, row.id, limit=9)) == 1
        await asyncio.to_thread(there.stop)


class _NestedWhileAsked(Direct):
    """The user nests the Agent after the move has read it and before the pause."""

    def __init__(self, target: TargetHost, registry: HostRegistry, under: UUID) -> None:
        super().__init__(target)
        self.registry, self.under = registry, under

    async def check(self, request: CheckRequest) -> CheckReply:
        _ = self.registry.set_nested_under(request.agent, self.under)
        return await super().check(request)


async def test_a_nesting_goes_with_the_agent(tmp_path: Path) -> None:
    above = UUID("0190d000-0000-7000-8000-0000000000aa")
    async with two_hosts(tmp_path) as (alpha, beta):
        target = _NestedWhileAsked(beta.target, alpha.registry, above)
        await alpha.source.move(AGENT, "beta", "why", target, lambda _: None)
        moved = beta.registry.entry(AGENT)
        assert moved is not None and moved.nested_under == above


async def test_an_agent_can_move_back(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "first stay")
        old = alpha.registry.entry(AGENT)
        assert old is not None
        await alpha.source.move(AGENT, "beta", "there", Direct(beta.target), lambda _: None)
        await _answered(beta, "away")

        # Nothing of the first stay is in the way.
        await beta.source.move(AGENT, "alpha", "and back", Direct(alpha.target), lambda _: None)

        await _answered(alpha, "home again")
        assert "first stay" in alpha.records(old.workspace)
        assert "away" in alpha.records(old.workspace)
        assert beta.registry.entry(AGENT) is None


async def test_an_inactive_agent_can_move_on_from_where_it_arrived(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        entry = alpha.registry.entry(AGENT)
        assert entry is not None and await alpha.workers.release(AGENT)
        alpha.registry.remove(AGENT)
        alpha.registry.register(entry.model_copy(update={"activate": False}))

        await alpha.source.move(AGENT, "beta", "there", Direct(beta.target), lambda _: None)
        assert AGENT in beta.registry.workspaces and AGENT not in beta.workers.active
        await beta.source.move(AGENT, "alpha", "and back", Direct(alpha.target), lambda _: None)

        assert alpha.registry.entry(AGENT) is not None
        assert beta.registry.entry(AGENT) is None


async def test_a_host_shows_an_agent_that_came_back_as_it_now_is(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        shown = ShownLabels(alpha.writes, lambda _: "born", lambda _: True)
        assert shown(AGENT) == "born"
        await alpha.source.move(AGENT, "beta", "there", Direct(beta.target), lambda _: None)
        with AGENT_DB.write(beta.agent_db(), darwin=False, timeout_s=2) as conn:
            _ = write_label(conn, "renamed away")
        # Inactive, so that no turn writes its database after it arrives.
        entry = beta.registry.entry(AGENT)
        assert entry is not None and await beta.workers.release(AGENT)
        beta.registry.remove(AGENT)
        beta.registry.register(entry.model_copy(update={"activate": False}))

        await beta.source.move(AGENT, "alpha", "and back", Direct(alpha.target), lambda _: None)

        assert shown(AGENT) == "renamed away"


@pytest.mark.parametrize(
    ("call", "after"), [("check", False), ("receive", False), ("receive", True)]
)
async def test_a_failure_before_the_commit_leaves_the_agent_running_here(
    tmp_path: Path, call: str, after: bool
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        with pytest.raises(ConnectionError):
            await alpha.source.move(
                AGENT, "beta", "why", Direct(beta.target, fail=call, after=after), lambda _: None
            )

        entry = alpha.registry.entry(AGENT)
        assert entry is not None and entry.moving is None
        assert beta.registry.entry(AGENT) is None
        await _answered(alpha, "still here")
        assert _notices(alpha) == []


async def test_an_agent_whose_script_does_not_end_goes_on_here(tmp_path: Path) -> None:
    def still_runs(_agent: UUID) -> None:
        raise RunsNotEndedError("process 7 of schedule 1 does not end")

    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        alpha.workers.release_schedules = still_runs
        with pytest.raises(RunsNotEndedError, match="process 7"):
            await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)

        entry = alpha.registry.entry(AGENT)
        assert entry is not None and entry.moving is None
        assert beta.registry.entry(AGENT) is None
        await _answered(alpha, "still here")


async def test_a_turn_stopped_for_a_move_that_failed_is_resumed(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        inbox_id = alpha.accept("fixture interruptible wait")
        entry = alpha.registry.entry(AGENT)
        assert entry is not None
        await wait_for(
            lambda: "fixture interruptible wait" in alpha.records(entry.workspace),
            "the turn did not start",
        )

        with pytest.raises(ConnectionError):
            await alpha.source.move(
                AGENT, "beta", "why", Direct(beta.target, fail="receive"), lambda _: None
            )

        # Nobody sends anything: the Agent is told it was stopped, and works again.
        await wait_for(
            lambda: "stopped your work" in alpha.records(entry.workspace),
            "the stopped turn was not resumed",
        )
        assert _turn_status(alpha, inbox_id) != "completed"


@pytest.mark.parametrize(("call", "after"), [("activate", False), ("activate", True)])
async def test_after_the_commit_the_same_request_finishes_the_move(
    tmp_path: Path, call: str, after: bool
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        with pytest.raises(MoveUnfinishedError) as unfinished:
            await alpha.source.move(
                AGENT,
                "beta",
                "why now",
                Direct(beta.target, fail=call, after=after),
                lambda _: None,
            )
        assert unfinished.value.target == "beta"
        with pytest.raises(NotCurrentHostError):
            _ = alpha.accept("sent in between")
        with pytest.raises(MoveUnfinishedError):
            await alpha.source.move(
                AGENT, "beta", "other words", Direct(beta.target), lambda _: None
            )

        await alpha.source.move(AGENT, "beta", "why now", Direct(beta.target), lambda _: None)

        assert alpha.registry.entry(AGENT) is None
        assert beta.registry.entry(AGENT) is not None
        assert len(_notices(beta)) == 1
        await _answered(beta, "after")


async def test_asking_an_activated_target_again_touches_no_file(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")

        class Changing(Direct):
            """The Agent writes on the target before the source hears that it runs there."""

            async def activate(self, request: ActivateRequest) -> ActivateReply:
                _ = await beta.target.activate(request)
                _ = (request.entry.workspace / "made-there").write_text("new")
                return await beta.target.activate(request)

        await alpha.source.move(AGENT, "beta", "why", Changing(beta.target), lambda _: None)

        new = beta.registry.entry(AGENT)
        assert new is not None
        assert (new.workspace / "made-there").read_text() == "new"
        # A later rerun finds the Agent there and does nothing.
        said: list[str] = []
        await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), said.append)
        assert said == ["the Agent is already on beta"]


async def test_a_host_that_starts_with_a_committed_move_holds_the_agent(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        with pytest.raises(MoveUnfinishedError):
            await alpha.source.move(
                AGENT, "beta", "why", Direct(beta.target, fail="activate"), lambda _: None
            )
        alpha.writes.paused.clear()
        alpha.workers.active.add(AGENT)

        alpha.source.hold_committed()

        assert AGENT not in alpha.workers.active
        with pytest.raises(NotCurrentHostError):
            _ = alpha.accept("after a restart")


async def test_refusals_change_nothing(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        with pytest.raises(MoveRefusedError, match="not another Host"):
            await alpha.source.move(AGENT, "alpha", "why", Direct(beta.target), lambda _: None)
        with pytest.raises(MoveRefusedError, match="message"):
            await alpha.source.move(AGENT, "beta", " ", Direct(beta.target), lambda _: None)
        store = alpha.workers.harness.store
        with RUNTIME_OVERRIDES_DB.write(store.database, darwin=False, timeout_s=2) as conn:
            _ = conn.execute(
                "INSERT INTO host_runtime_overrides (agent, pin, switched) VALUES (?, 'no pin', 0)",
                (str(AGENT),),
            )
        store.load()
        with pytest.raises(MoveRefusedError, match="its saved settings cannot be read"):
            await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)
        other = beta.meiva_home
        assert AGENT in alpha.workers.active and alpha.registry.entry(AGENT) is not None
        assert not (other / "spawned-workspaces").exists()


class _AsksMeanwhile(Direct):
    """New settings are asked for while the target is asked whether it takes the Agent."""

    def __init__(self, target: TargetHost, ask: Callable[[], Awaitable[None]]) -> None:
        super().__init__(target)
        self._ask = ask

    async def check(self, request: CheckRequest) -> CheckReply:
        await self._ask()
        return await super().check(request)


@pytest.mark.parametrize("meanwhile", [False, True])
async def test_an_agent_whose_new_settings_wait_does_not_move(
    tmp_path: Path, meanwhile: bool
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        workers = alpha.workers
        _ = alpha.accept("fixture interruptible wait")
        entry = alpha.registry.entry(AGENT)
        assert entry is not None
        await wait_for(
            lambda: "fixture interruptible wait" in alpha.records(entry.workspace),
            "the turn did not start",
        )

        async def ask() -> None:
            request = UserConfigure(agent=AGENT, override=RuntimePin(model="later"))
            await workers.harness.configure(AGENT, request, workers.roster)
            assert workers.harness.store.waiting(AGENT) is not None

        lane = workers.lanes[AGENT]
        if not meanwhile:
            await ask()
        target = _AsksMeanwhile(beta.target, ask) if meanwhile else Direct(beta.target)
        with pytest.raises(MoveRefusedError, match="new settings are saved for it"):
            await alpha.source.move(AGENT, "beta", "why", target, lambda _: None)

        row = alpha.registry.entry(AGENT)
        assert row is not None and row.moving is None and AGENT in workers.active
        assert beta.registry.entry(AGENT) is None
        # What is known before the move starts does not even stop the turn.
        assert (workers.lanes[AGENT] is lane) is not meanwhile


class _TakesFiles(Direct):
    """Does `then` once the files arrived: the Agent's writes have stopped, its row is not sent."""

    def __init__(self, target: TargetHost, then: Callable[[], None]) -> None:
        super().__init__(target)
        self._then = then

    @override
    async def receive(self, transfer_id: str, bundle: Iterator[bytes]) -> None:
        await super().receive(transfer_id, bundle)
        await asyncio.to_thread(self._then)


@pytest.mark.parametrize("frozen", [False, True])
async def test_new_settings_that_were_saved_are_not_lost_by_a_move(
    tmp_path: Path, frozen: bool
) -> None:
    """They are asked for in a turn, and written only when the move has passed its first checks."""
    async with two_hosts(tmp_path) as (alpha, beta):
        workers, harness, loop = alpha.workers, alpha.workers.harness, asyncio.get_running_loop()
        _ = alpha.accept("fixture interruptible wait")
        entry = alpha.registry.entry(AGENT)
        assert entry is not None
        await wait_for(
            lambda: "fixture interruptible wait" in alpha.records(entry.workspace),
            "the turn did not start",
        )
        judging, go_on = asyncio.Event(), threading.Event()
        make_settings = harness.make_settings

        def slow(settings: AgentConfig) -> HostHarnessConfig:
            _ = loop.call_soon_threadsafe(judging.set)
            assert go_on.wait(10)
            return make_settings(settings)

        harness.make_settings = slow
        request = UserConfigure(agent=AGENT, override=RuntimePin(model="later"))
        asked = asyncio.create_task(harness.configure(AGENT, request, workers.roster))
        _ = await judging.wait()

        def write_now() -> None:
            go_on.set()
            _ = asyncio.run_coroutine_threadsafe(asyncio.wait((asked,)), loop).result(10)

        source, target = alpha.source, Direct(beta.target)
        if frozen:
            target = _TakesFiles(beta.target, write_now)
        else:
            # The Agent's shell ends right before its writes stop, and the time of that is written.
            _ = alpha.shells.allocate(AGENT, AllocateShellSession(cwd="/work", ttl_seconds=60))

            def ended_at() -> datetime:
                write_now()
                return system_clock().now()

            shells = HostShells(alpha.writes, alpha.home, ended_at)
            shells.open()
            source = replace(source, shells=shells)
        move = source.move(AGENT, "beta", "why", target, lambda _: None)
        if frozen:
            await move
            with pytest.raises(AgentMovingError):
                await asked
            assert beta.registry.entry(AGENT) is not None
        else:
            with pytest.raises(MoveRefusedError, match="new settings are saved for it"):
                await move
            await asked
            shown = harness.waiting[AGENT]
            assert shown.model == "later" and shown.problem is None
            assert AGENT in workers.active
            assert beta.registry.entry(AGENT) is None


def _cli_pid(machine: Machine) -> int:
    with AGENT_DB.read(machine.agent_db(), timeout_s=2) as conn:
        cursor = conn.execute("SELECT pid FROM host_harness_process")
        [(pid,)] = _PIDS.validate_python(object_of(cursor.fetchall), strict=True)
    return pid


def _running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def test_a_cli_that_will_not_close_is_ended_before_the_agent_runs_again(
    tmp_path: Path,
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        _ = alpha.accept("fixture interruptible wait")
        entry = alpha.registry.entry(AGENT)
        assert entry is not None
        await wait_for(
            lambda: "fixture interruptible wait" in alpha.records(entry.workspace),
            "the turn did not start",
        )
        old = _cli_pid(alpha)
        assert _running(old)
        # Marking the turn as stopped fails, so the lane never gets as far as closing the CLI.
        _sql(
            alpha,
            "CREATE TRIGGER fault BEFORE UPDATE ON host_open_turn "
            "BEGIN SELECT RAISE(ABORT, 'fault'); END",
        )

        with pytest.raises(MoveRefusedError, match="could not be closed"):
            await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)

        assert not _running(old)
        _sql(alpha, "DROP TRIGGER fault")
        await _answered(alpha, "still here")
        assert _cli_pid(alpha) != old


def _sql(machine: Machine, statement: str) -> None:
    with AGENT_DB.write(machine.agent_db(), darwin=False, timeout_s=2) as conn:
        _ = conn.execute(statement)


class _Unsent(Direct):
    """A target that the request to activate does not reach in time."""

    def __init__(self, target: TargetHost) -> None:
        super().__init__(target)
        self.requests: list[ActivateRequest] = []

    async def activate(self, request: ActivateRequest) -> ActivateReply:
        self.requests.append(request)
        raise ConnectionError("no reply in time")


async def test_asks_to_activate_at_the_same_time_all_answer_activated(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        unsent = _Unsent(beta.target)
        with pytest.raises(MoveUnfinishedError):
            await alpha.source.move(AGENT, "beta", "why", unsent, lambda _: None)
        [request] = unsent.requests

        # The first ask and reruns', which come while the first still places the files.
        replies = await asyncio.gather(*(beta.target.activate(request) for _ in range(4)))

        assert [reply.outcome for reply in replies] == [Activation.ACTIVATED] * 4
        await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)
        assert alpha.registry.entry(AGENT) is None and beta.registry.entry(AGENT) is not None


async def test_a_move_goes_on_when_the_request_for_it_is_dropped(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        started = asyncio.Event()

        def said(_line: str) -> None:
            started.set()

        request = asyncio.create_task(
            alpha.source.move(AGENT, "beta", "why", Direct(beta.target), said)
        )
        _ = await started.wait()
        _ = request.cancel()

        await wait_for(lambda: alpha.registry.entry(AGENT) is None, "the move did not finish")
        assert beta.registry.entry(AGENT) is not None


async def test_a_receive_given_up_leaves_nothing_behind(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        transfer = "0" * 32
        source = tmp_path / "source"
        source.mkdir()
        _ = (source / "large").write_bytes(b"x" * 1_000_000)
        item = PackItem(source, Destination(root=Root.MEIVA_HOME, path="received"))
        half, go_on = threading.Event(), threading.Event()

        def stalling() -> Iterator[bytes]:
            for number, chunk in enumerate(pack(transfer, [item])):
                if number == 5:
                    _ = half.set()
                    _ = go_on.wait(10)
                yield chunk

        receiving = asyncio.create_task(beta.target.receive(transfer, stalling()))
        _ = await asyncio.to_thread(half.wait, 10)
        assert list(beta.meiva_home.glob(".meiva-transfer-*"))
        _ = receiving.cancel()
        await asyncio.sleep(0.05)
        # The thread still writes, so nothing is removed yet.
        assert list(beta.meiva_home.glob(".meiva-transfer-*"))
        go_on.set()
        with pytest.raises(asyncio.CancelledError):
            await receiving

        assert not list(beta.meiva_home.glob(".meiva-transfer-*"))
        assert not (beta.home / "state" / "transfer" / transfer).exists()
        assert alpha.registry.entry(AGENT) is not None


async def test_a_cancelled_move_stays_and_a_late_ask_to_activate_takes_nothing(
    tmp_path: Path,
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        unsent = _Unsent(beta.target)
        with pytest.raises(MoveUnfinishedError):
            await alpha.source.move(AGENT, "beta", "why", unsent, lambda _: None)

        await alpha.source.cancel(AGENT, Direct(beta.target), lambda _: None)
        late = await beta.target.activate(unsent.requests[0])

        assert late.outcome is Activation.REFUSED
        assert beta.registry.entry(AGENT) is None
        await _answered(alpha, "after")


@pytest.mark.parametrize("since", ["the Agent moved on", "there was no record of it yet"])
async def test_a_move_the_target_has_taken_cannot_be_cancelled(tmp_path: Path, since: str) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        target = Direct(beta.target, fail="activate", after=True)
        with pytest.raises(MoveUnfinishedError):
            await alpha.source.move(AGENT, "beta", "why", target, lambda _: None)
        if since == "the Agent moved on":
            _ = await beta.workers.release(AGENT)
            beta.registry.remove(AGENT)
        else:
            # A move an earlier version accepted left only the Agent itself.
            with beta.registry.write() as conn:
                _ = conn.execute("DELETE FROM host_registry_documents WHERE name LIKE 'move:%'")

        with pytest.raises(MoveRefusedError, match="already moved to beta"):
            await alpha.source.cancel(AGENT, Direct(beta.target), lambda _: None)

        entry = alpha.registry.entry(AGENT)
        assert entry is not None and entry.moving is not None
        await alpha.source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)
        assert alpha.registry.entry(AGENT) is None


async def test_a_move_is_not_cancelled_while_the_target_cannot_be_asked(tmp_path: Path) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        with pytest.raises(MoveUnfinishedError):
            await alpha.source.move(AGENT, "beta", "why", _Unsent(beta.target), lambda _: None)

        with pytest.raises(MoveRefusedError, match="beta"):
            await alpha.source.cancel(AGENT, Direct(beta.target, fail="abandon"), lambda _: None)

        entry = alpha.registry.entry(AGENT)
        assert entry is not None and entry.moving is not None


async def test_a_file_that_goes_away_while_the_size_is_counted_does_not_stop_the_move(
    tmp_path: Path,
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        entry = alpha.registry.entry(AGENT)
        assert entry is not None
        first, second = entry.workspace / "a.tmp", entry.workspace / "b.tmp"
        _ = first.write_text("x")
        _ = second.write_text("x")

        def removing(root: Path, *, missing_ok: bool) -> Iterator[tuple[str, Path, os.stat_result]]:
            for name, path, found in walk(root, missing_ok=missing_ok):
                # Its directory is listed by now, so the count still expects the second file.
                if path == first:
                    second.unlink()
                yield name, path, found

        source = replace(alpha.source, tree=removing)
        await source.move(AGENT, "beta", "why", Direct(beta.target), lambda _: None)

        assert beta.registry.entry(AGENT) is not None
        assert not second.exists()


class _RemovesWhilePacked(Direct):
    """Removes a file once the listing that holds it is taken and before it is read."""

    def __init__(self, target: TargetHost, after: bytes, victim: Path) -> None:
        super().__init__(target)
        self.after, self.victim = after, victim

    async def receive(self, transfer_id: str, bundle: Iterator[bytes]) -> None:
        def removing() -> Iterator[bytes]:
            for chunk in bundle:
                yield chunk
                if self.after in chunk:
                    self.victim.unlink(missing_ok=True)

        await self.target.receive(transfer_id, removing())


async def test_a_file_that_goes_away_while_it_is_packed_keeps_the_agent_and_is_named(
    tmp_path: Path,
) -> None:
    async with two_hosts(tmp_path) as (alpha, beta):
        await _answered(alpha, "before")
        entry = alpha.registry.entry(AGENT)
        assert entry is not None
        _ = (entry.workspace / "a.tmp").write_text("the first file")
        _ = (entry.workspace / "b.tmp").write_text("x")
        target = _RemovesWhilePacked(beta.target, b"the first file", entry.workspace / "b.tmp")

        with pytest.raises(MoveRefusedError, match=r"b\.tmp"):
            await alpha.source.move(AGENT, "beta", "why", target, lambda _: None)

        assert beta.registry.entry(AGENT) is None
        await _answered(alpha, "after")
