import asyncio
import json
import os
import re
import signal
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import UUID

import psutil
import pytest

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.messages.reply_intent import REPLY_VISIBILITY_RULE
from base.api_contracts.agent_contract import Harness
from base.api_contracts.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_local
from base.host.boundary.untyped import object_sequence
from base.lm.harness import HarnessInput
from base.lm.harness.session import BackgroundKind
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.external.host_harness_proofs import (
    HostHarnessProofs,
)
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.external.host_residents import (
    HostResidents,
    process_tree_rss,
)
from services.agent_runner.agent_host.invocation.external.resident_policy import ResidentPolicy
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from services.agent_runner.agent_host.invocation.host_runtime.tests.host_fixture import (
    ProjectedDeliveredTurn,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps
from services.agent_runner.agent_host.invocation.settlement.cli_turns import (
    CliTurn,
    read_cli_turn,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import RecordProfile
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_inputs,
)

_STOPPED = "Background work that was still running stopped"
_OWN_TURN = "a turn the CLI started by itself is running"
_CLI = Path(__file__).parents[1] / "provider" / "tests" / "host_claude_cli.py"


class _Wake:
    def __init__(self) -> None:
        self.woken = asyncio.Event()

    def wake(self, agent: UUID) -> None:
        assert agent == AGENT
        self.woken.set()


def _timeline_page(writes: HostLocalWrites, limit: int):
    return tuple(
        entry
        for entry in ProjectionReader(writes).read_candidates(
            AGENT,
            cursor=None,
            descending=False,
            limit=limit,
            authorize=None,
            replay_work=False,
        )
        if isinstance(entry, ProjectedTimelineEntry)
    )


@dataclass
class _Host:
    writes: HostLocalWrites
    wake: _Wake
    config: HostHarnessConfig
    adapter: HostHarnessAdapter
    delivery: DeliveryService
    proofs: HostHarnessProofs
    _seen: set[int]
    finished: asyncio.Event

    def accept(self, text: str) -> None:
        sender = OriginPrincipal(f"agent:{OTHER_AGENT}")
        _ = self.writes.accept(InboundRequest(AGENT, sender, OperationKey(text), "chat", text))

    def _unseen(self) -> ProjectedDeliveredTurn | None:
        pages = tuple(
            entry
            for entry in ProjectionReader(self.writes).read_candidates(
                AGENT,
                cursor=None,
                descending=False,
                limit=64,
                authorize=None,
                replay_work=False,
            )
            if isinstance(entry, ProjectedTimelineEntry) and entry.projected is not None
        )
        for entry in pages:
            turn = entry.projected
            assert turn is not None
            with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
                inputs = read_projected_turn_inputs(conn, turn.turn_key)
            ids = list(inputs)
            if not ids or all(i in self._seen for i in ids):
                continue
            self._seen.update(ids)
            primary = ids[0]
            return ProjectedDeliveredTurn(primary, entry.fact.receipt.inbox_operation_id, turn)
        return None

    async def next(self) -> ProjectedDeliveredTurn:
        record = await self.settle()
        assert record.status is HostTurnStatus.COMPLETED and record.result is not None
        return record

    async def settle(self) -> ProjectedDeliveredTurn:
        while True:
            if (record := self._unseen()) is not None:
                return record
            self.finished.clear()
            stop = asyncio.Event()
            self.wake.woken.set()
            worker = asyncio.create_task(self.delivery.run_inbox(AGENT, self.wake.woken, stop))
            try:
                await asyncio.wait_for(self.finished.wait(), timeout=8)
            finally:
                stop.set()
                self.wake.woken.set()
                worker.cancel()
                _ = await asyncio.gather(worker, return_exceptions=True)
            if (record := self._unseen()) is not None:
                return record

    async def interrupt(self, text: str) -> ProjectedDeliveredTurn:
        """Run `text` as a turn and stop it once the CLI has its input."""
        running = asyncio.create_task(self.settle())
        record = self.config.provider_home / "projects"
        while not any(text in path.read_text() for path in record.rglob("*.jsonl")):
            await asyncio.sleep(0.02)
        (entry,) = (e for e in _timeline_page(self.writes, 64) if e.fact.content == text)
        inbox_id = entry.fact.receipt.inbox_id
        _ = await asyncio.to_thread(self.delivery.request_cancel, AGENT, inbox_id)
        return await running

    async def reply(self, record: ProjectedDeliveredTurn) -> str:
        reply = await asyncio.to_thread(self.delivery.read_reply, AGENT, record.inbox_id)
        assert reply is not None
        return reply

    def launches(self) -> list[str]:
        path = self.config.provider_home / "launches"
        return path.read_text(encoding="utf-8").splitlines()

    def pids(self) -> list[int]:
        return [int(line.split()[2]) for line in self.launches()]

    def inbounds(self) -> list[tuple[str, str, str]]:
        page = _timeline_page(self.writes, 64)
        return [(e.fact.receipt.principal.value, e.fact.kind, e.fact.content) for e in page]

    def release(self, name: str) -> None:
        (_record_dir(self.config) / name).touch()

    def cli_turns(self) -> tuple[CliTurn, ...]:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            rows = object_sequence(
                conn.execute(
                    "SELECT publication_id, seq FROM agent_timeline_row "
                    "WHERE kind = 'cli_turn' ORDER BY seq"
                ).fetchall()
            )
            turns: list[CliTurn] = []
            for row in rows:
                match row:
                    case (int() as publication_id, int() as seq):
                        turn = read_cli_turn(conn, publication_id, timeline_seq=seq)
                        if turn is not None:
                            turns.append(turn)
                    case _:
                        raise ValueError("Malformed CLI turn timeline row")
            return tuple(turns)

    async def cli_turn(self, count: int = 1) -> CliTurn:
        """Waits until the timeline holds `count` turns the CLI ran by itself; the newest of them."""
        while len(turns := self.cli_turns()) < count:
            await asyncio.sleep(0.02)
        return turns[-1]

    def kinds(self) -> list[str]:
        return [kind for _, kind, _ in self.inbounds()]


def _activate(home: Path, wake: _Wake) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, wake)
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _claude(root: Path) -> HostHarnessConfig:
    workspace, provider = root / "work", root / ".claude"
    workspace.mkdir()
    provider.mkdir()
    stub = root / "claude"
    _ = stub.write_text(f"#!{sys.executable}\n{_CLI.read_text(encoding='utf-8')}", encoding="utf-8")
    stub.chmod(0o700)
    return HostHarnessConfig(
        Harness.CLAUDE_CODE,
        workspace,
        {"HOME": str(root)},
        stub,
        provider,
        meiva_home=root / "meiva-home",
    )


def _record_dir(config: HostHarnessConfig) -> Path:
    return config.provider_home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(config.workspace))


async def _holding_work(host: _Host) -> None:
    """Waits for the CLI's report of background work, which may follow the turn's record proof."""
    while not host.adapter.schedule_work(AGENT):
        await asyncio.sleep(0.02)


def _host(
    tmp_path: Path,
    *,
    register_tools: Callable[[HarnessTurn, HostHarnessConfig], HostToolLaunch] | None = None,
    policy: ResidentPolicy | None = None,
) -> _Host:
    root = tmp_path.resolve()
    host = root / "host"
    host.mkdir()
    wake = _Wake()
    writes = _activate(host, wake)
    config = _claude(root)
    clock = system_clock()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, register_tools=register_tools, resident_policy=policy
    )
    proofs = HostHarnessProofs({AGENT: config}, writes, clock=clock)
    finished = asyncio.Event()
    delivery = DeliveryService(
        writes,
        clock,
        adapter,
        profiles=lambda _agent, harness: RecordProfile(
            harness,  # pyright: ignore[reportArgumentType]
            provider_home=config.record_provider_home(harness),
            workspace=config.workspace,
        ),
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
        on_turn_finished=finished.set,
    )
    return _Host(writes, wake, config, adapter, delivery, proofs, set(), finished)


async def _next_turn_shares_the_cli(host: _Host, pid: int, session: str | None) -> None:
    """A turn accepted while background work runs is answered by the same CLI and session."""
    host.accept("while it runs")
    second = await host.next()
    assert second.result is not None and second.result.session_id == session
    assert await host.reply(second) == "reply 2: while it runs"
    assert host.pids() == [pid], "the next turn runs in the same CLI"


async def _background_work_answers(
    host: _Host, release: str, answer: str, first: ProjectedDeliveredTurn, session: str | None
) -> None:
    """Release the held background work; the CLI's own answer is a turn of its own."""
    host.release(release)
    report = await host.cli_turn()
    assert report.result.session_id == session
    reply = await host.proofs.read_reply(AGENT, report.result)
    assert reply == answer, "the CLI's own answer is a turn of its own"
    assert host.kinds() == ["chat", "chat"], "a turn of the CLI's own is no inbox row"
    assert all(principal != "system" for principal, _, _ in host.inbounds())
    while host.adapter.schedule_work(AGENT):
        await asyncio.sleep(0.05)


@pytest.mark.parametrize(
    ("prompt", "release", "answer"),
    [
        ("fixture background task", "release-background-fixture", "background fixture done"),
        ("fixture background bash", "release-bash-fixture", "background bash done"),
    ],
    ids=["async-sub-agent", "background-bash"],
)
async def test_turns_share_one_cli_and_background_work_finishes_after_its_turn(
    tmp_path: Path, prompt: str, release: str, answer: str
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept(prompt)
        first = await host.next()
        assert first.result is not None
        session = first.result.session_id
        (pid,) = host.pids()
        assert psutil.pid_exists(pid), "a settled turn leaves the agent's CLI running"
        await _holding_work(host)

        await _next_turn_shares_the_cli(host, pid, session)
        await _background_work_answers(host, release, answer, first, session)

        host.accept("after the work")
        third = await host.next()
        assert third.result is not None and third.result.session_id == session
        assert host.pids() == [pid], "finished background work does not close the CLI"
        assert psutil.pid_exists(pid)
    assert not psutil.pid_exists(pid), "closing the host closes the CLI"


async def test_a_scheduled_wakeup_fires_after_its_turn_settled(tmp_path: Path) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept("fixture schedule wakeup")
        first = await host.next()
        await _holding_work(host)
        kinds = [item.kind for item in host.adapter.schedule_work(AGENT)]
        assert kinds == [BackgroundKind.WAKEUP]
        host.release("release-wakeup-fixture")
        fired = await host.cli_turn()
        assert await host.proofs.read_reply(AGENT, fired.result) == "wakeup fired"
        assert (fired.after_inbox_id, host.kinds()) == (first.inbox_id, ["chat"])
        await _the_cli_turn_is_the_last_message(host)
        assert len(host.pids()) == 1


async def _the_cli_turn_is_the_last_message(host: _Host) -> None:
    reader = ProjectionReader(
        host.writes,
        cli_reply=host.proofs.read_reply,
        now=system_clock().now,
    )
    latest = await reader.read_latest_reply(AGENT, authorize=lambda _state: None)
    assert latest == "wakeup fired", "the newest publication is the last message"


async def test_an_input_racing_the_cli_s_own_turn_is_proved_on_its_own(tmp_path: Path) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept("fixture held background task")
        first = await host.next()
        host.release("release-held-fixture")
        kinds = {BackgroundKind.TURN}
        while not kinds & {item.kind for item in host.adapter.schedule_work(AGENT)}:
            await asyncio.sleep(0.02)

        host.accept("racing input")
        racing = asyncio.create_task(host.next())
        await asyncio.sleep(0.3)
        assert not racing.done(), "the CLI runs the input after its own turn"
        host.release("release-answer-fixture")
        raced = await racing
        assert (await host.reply(raced)).endswith(": racing input")
        own = await host.cli_turn()
        assert await host.proofs.read_reply(AGENT, own.result) == "held background done"
        assert own.after_inbox_id in (first.inbox_id, raced.inbox_id)
        assert host.kinds() == ["chat", "chat"]
        assert len(host.pids()) == 1


async def _own_turn_open(host: _Host) -> None:
    """Waits until the CLI runs a turn of its own (not while it is only expected to)."""
    while _OWN_TURN not in {item.description for item in host.adapter.schedule_work(AGENT)}:
        await asyncio.sleep(0.02)


async def test_an_input_the_cli_joins_to_its_own_turn_settles_from_that_turn(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept("fixture absorbing background task")
        first = await host.next()
        host.release("release-absorb-fixture")
        await _own_turn_open(host)

        host.accept("joined input")
        joined = await host.next()
        assert joined.inbox_id > first.inbox_id
        assert await host.reply(joined) == "absorbing background done"
        assert joined.result is not None and first.result is not None
        assert joined.result.session_id == first.result.session_id
        assert joined.result.provider_turn_id
        assert host.kinds() == ["chat", "chat"]
        assert not host.cli_turns(), "the turn that answered the input is not reported again"

        host.accept("after the joined input")
        after = await host.next()
        assert (await host.reply(after)).endswith(": after the joined input")
        assert len(host.pids()) == 1


async def test_an_interrupt_ends_the_turn_in_band_and_keeps_the_cli_and_its_work(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept("fixture background task")
        _ = await host.next()
        await _holding_work(host)
        (pid,) = host.pids()

        host.accept("fixture interruptible wait")
        stopped = await host.interrupt("fixture interruptible wait")
        assert stopped.status is HostTurnStatus.FAILED
        assert stopped.failure_reason is HostTurnFailure.INTERRUPTED
        assert psutil.pid_exists(pid) and host.pids() == [pid], "the interrupt keeps the CLI"
        assert host.adapter.schedule_work(AGENT), "and its background work"

        host.release("release-background-fixture")
        report = await host.cli_turn()
        assert await host.proofs.read_reply(AGENT, report.result) == "background fixture done"
        assert host.kinds() == ["chat", "chat"]
        host.accept("after the interrupt")
        after = await host.next()
        assert (await host.reply(after)).endswith(": after the interrupt")
        assert host.pids() == [pid]
        assert all(principal != "system" for principal, _, _ in host.inbounds())


async def test_an_unanswered_interrupt_closes_the_cli_and_the_next_turn_resumes(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path, policy=ResidentPolicy(interrupt_seconds=0.5))
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept("before the interrupt")
        first = await host.next()
        assert first.result is not None
        host.accept("fixture deaf wait")
        stopped = await host.interrupt("fixture deaf wait")
        assert stopped.status is HostTurnStatus.FAILED
        assert stopped.failure_reason is HostTurnFailure.INTERRUPTED
        (pid,) = host.pids()
        while psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
            await asyncio.sleep(0.02)

        host.accept("after the fallback")
        after = await host.next()
        assert (await host.reply(after)).endswith(": after the fallback")
        launches = host.launches()
        assert len(launches) == 2
        assert launches[1].startswith(f"resume {first.result.session_id} ")


async def test_a_killed_cli_frees_the_resident_and_the_next_turn_resumes(tmp_path: Path) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept("fixture background task")
        first = await host.next()
        assert first.result is not None
        (pid,) = host.pids()
        await _holding_work(host)

        os.kill(pid, signal.SIGKILL)
        while host.adapter.schedule_work(AGENT):
            await asyncio.sleep(0.05)

        notice = await host.next()
        assert _STOPPED in await host.reply(notice)
        assert notice.result is not None and notice.result.session_id == first.result.session_id
        launches = host.launches()
        assert len(launches) == 2 and launches[1].startswith(f"resume {first.result.session_id} ")

        host.accept("after the crash")
        after = await host.next()
        assert await host.reply(after) == "reply 3: after the crash"
        assert len(host.launches()) == 2


async def test_closing_the_host_tells_the_agent_and_a_restart_resumes_the_record(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(30):
        async with host.adapter.resident_scope():
            host.accept("fixture background task")
            first = await host.next()
            assert first.result is not None
            (pid,) = host.pids()
            await _holding_work(host)
            host.wake.woken.clear()
        assert not psutil.pid_exists(pid), "closing the host stops the CLI and its work"
        assert host.wake.woken.is_set(), "the stopped work is reported to the agent's inbox"
        async with host.adapter.resident_scope():
            notice = await host.next()
            assert notice.result is not None
            assert notice.result.session_id == first.result.session_id
            assert _STOPPED in await host.reply(notice)
            assert host.launches()[1].startswith(f"resume {first.result.session_id} ")


async def test_a_shutdown_during_a_turn_leaves_one_note_of_the_turn_and_the_lost_work(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept("fixture background task")
        _ = await host.next()
        await _holding_work(host)
        host.accept("fixture interruptible wait")
        running = asyncio.create_task(host.settle())
        record = host.config.provider_home / "projects"
        while not any(
            "fixture interruptible wait" in path.read_text() for path in record.rglob("*.jsonl")
        ):
            await asyncio.sleep(0.02)
        host.delivery.cancel_for_shutdown()
        stopped = await running
        assert stopped.failure_reason is HostTurnFailure.INTERRUPTED
    notes = [content for principal, _, content in host.inbounds() if principal == "system"]
    assert len(notes) == 1, "one stop leaves one note"
    assert f"inbox #{stopped.inbox_id}" in notes[0] and "will not be replayed" in notes[0]
    assert _STOPPED in notes[0] and "fixture sub-agent" in notes[0]


class _Registrations:
    """Records the SDK registrations the provider opens, renews and closes, in order."""

    def __init__(self) -> None:
        self.events: list[tuple[str, int | None]] = []

    def tools(self, _turn: HarnessTurn, config: HostHarnessConfig) -> HostToolLaunch:
        return HostToolLaunch(
            config.workspace / "sdk.sock",
            Path(sys.executable),
            self._register,
            may_identify=False,
            may_send=False,
        )

    @contextmanager
    def _register(self, pid: int | None) -> Generator[None]:
        self.events.append(("open", pid))
        try:
            yield
        finally:
            self.events.append(("close", pid))


async def test_the_sdk_registration_lives_as_long_as_the_resident_cli(tmp_path: Path) -> None:
    registrations = _Registrations()
    host = _host(tmp_path, register_tools=registrations.tools)
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept("fixture background task")
        _ = await host.next()
        (pid,) = host.pids()
        assert registrations.events == [("open", pid)], "the settled turn keeps the CLI's SDK"
        host.accept("while it runs")
        _ = await host.next()
        assert registrations.events == [("open", pid)]

        os.kill(pid, signal.SIGKILL)
        while host.adapter.schedule_work(AGENT):
            await asyncio.sleep(0.05)
        while ("close", pid) not in registrations.events:
            await asyncio.sleep(0.05)
        notice = await host.next()
        (_, resumed) = host.pids()
        assert _STOPPED in await host.reply(notice)
        assert registrations.events[-1] == ("open", resumed), "a dead CLI's registration closes"
    assert registrations.events[-1] == ("close", resumed)


async def test_an_idle_resident_outlives_no_ttl_unless_it_holds_background_work(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    now = [0.0]
    residents = HostResidents(
        host.writes,
        system_clock(),
        policy=ResidentPolicy(idle_ttl_seconds=60.0),
        monotonic=lambda: now[0],
    )
    work = ProviderWorkSteps(_ignore_step, clock=system_clock().now)

    async def turn(key: str, content: str, resume: str | None) -> str:
        outcome = await residents.run(
            AGENT,
            host.config,
            HarnessInput.of(key, content),
            resume,
            draft=None,
            work=work,
            steering=None,
        )
        assert outcome.status == "completed" and outcome.session_id is not None, outcome
        return outcome.session_id

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        residents.bind(tasks)
        session = await turn("held", "fixture background task", None)
        (pid,) = host.pids()
        now[0] = 3600.0
        await residents.sweep()
        assert residents.resident_pid(AGENT) == pid, "background work exempts the TTL"

        host.release("release-background-fixture")
        while residents.schedule_work(AGENT):
            await asyncio.sleep(0.05)
        _ = await turn("idle", "plain", session)
        now[0] = 3630.0
        await residents.sweep()
        assert residents.resident_pid(AGENT) == pid, "an idle CLI stays within the TTL"
        now[0] = 3700.0
        await residents.sweep()
        assert residents.resident_pid(AGENT) is None
        assert not psutil.pid_exists(pid)
        residents.bind(None)


async def test_a_failed_provider_task_still_closes_every_resident_cli(tmp_path: Path) -> None:
    host = _host(tmp_path)
    residents = HostResidents(host.writes, system_clock())
    work = ProviderWorkSteps(_ignore_step, clock=system_clock().now)
    pids: list[int | None] = []

    async def fail() -> None:
        raise RuntimeError("a provider task failed")

    async with asyncio.timeout(30), residents.closing():
        with pytest.raises(ExceptionGroup) as failed:
            async with asyncio.TaskGroup() as tasks:
                residents.bind(tasks)
                outcome = await residents.run(
                    AGENT,
                    host.config,
                    HarnessInput.of("aborting", "fixture background task"),
                    None,
                    draft=None,
                    work=work,
                    steering=None,
                )
                assert outcome.status == "completed"
                pids.append(residents.resident_pid(AGENT))
                _ = tasks.create_task(fail())
                try:
                    await asyncio.sleep(30)
                finally:
                    await residents.close()
        assert failed.group_contains(RuntimeError, match="a provider task failed")
    (pid,) = pids
    assert pid is not None and not psutil.pid_exists(pid), "the CLI is closed"
    assert ("system", "chat") in {(who, kind) for who, kind, _ in host.inbounds()}, (
        "the agent hears which background work stopped"
    )


async def _ignore_step(_step: object) -> None:
    return None


async def test_operator_compact_runs_on_an_idle_external_agent(tmp_path: Path) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(10), host.adapter.resident_scope():
        host.accept("first")
        first = await host.next()
        assert first.result is not None
        host.accept("/compact")
        compacted = await host.next()
        assert compacted.result is not None
        assert compacted.result.provider_turn_id == "compact"
        assert compacted.result.session_id == first.result.session_id
        assert compacted.publication_id is None
        host.accept("after")
        following = await host.next()
        assert following.result is not None
        assert following.result.session_id == first.result.session_id


async def test_operator_compact_waits_for_a_running_turn_like_a_queue_row(tmp_path: Path) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(20), host.adapter.resident_scope():
        host.accept("fixture work step")
        first_task = asyncio.create_task(host.next())
        while not any(
            path.is_file() and "fixture work step" in path.read_text()
            for path in _record_dir(host.config).rglob("*.jsonl")
        ):
            await asyncio.sleep(0.02)
        operator = OriginPrincipal(f"operator:{host.writes.node.cluster_id}")
        compact = host.writes.accept(
            InboundRequest(
                AGENT,
                operator,
                OperationKey("compact"),
                "chat",
                "/compact",
                delivery=InboxDelivery.STEER,
            )
        )
        await asyncio.sleep(0.2)
        assert host._unseen() is None, "held until idle"
        host.release("release-work-fixture")
        first = await first_task
        assert first is not None and first.status is HostTurnStatus.COMPLETED
        compacted = await host.settle()
        assert compacted.inbox_id == compact.receipt.inbox_id
        assert compacted.result is not None
        assert compacted.result.provider_turn_id == "compact"


async def test_operator_compact_defers_until_the_cli_s_own_turn_ends(tmp_path: Path) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(30), host.adapter.resident_scope():
        host.accept("fixture held background task")
        first = await host.next()
        assert first.result is not None
        host.release("release-held-fixture")
        while BackgroundKind.TURN not in {item.kind for item in host.adapter.schedule_work(AGENT)}:
            await asyncio.sleep(0.02)
        host.accept("/compact")
        compacting = asyncio.create_task(host.settle())
        await asyncio.sleep(0.3)
        assert not compacting.done(), "compact waits for the CLI's own turn to end"
        host.release("release-answer-fixture")
        compacted = await compacting
        assert compacted.result is not None
        assert compacted.result.provider_turn_id == "compact"
        assert compacted.result.session_id == first.result.session_id
        own = await host.cli_turn()
        assert await host.proofs.read_reply(AGENT, own.result) == "held background done"


async def test_the_recorded_memory_of_a_cli_counts_its_descendants() -> None:
    child = await asyncio.create_subprocess_exec("sleep", "30")
    try:
        alone = process_tree_rss(child.pid)
        total = process_tree_rss(os.getpid())
        assert alone is not None and total is not None and total > alone > 0
    finally:
        child.kill()
        _ = await child.wait()
    assert process_tree_rss(child.pid) is None


@pytest.mark.parametrize(
    ("prompt", "compactions"),
    [
        ("fixture ordinary", 0),
        ("fixture compact once", 1),
        ("fixture compact twice", 2),
    ],
)
async def test_claude_restores_the_standing_window(
    tmp_path: Path, prompt: str, compactions: int
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(10), host.adapter.resident_scope():
        host.accept(prompt)
        first = await host.next()
        assert first.result is not None
        host.accept("follow-up")
        _ = await host.next()

    transcript = (_record_dir(host.config) / f"{first.result.session_id}.jsonl").read_text()
    assert transcript.count("The harness compacted its context.") == compactions
    assert transcript.count("Notice from MMH (turn guidance)") == 1 + compactions
    assert transcript.count(REPLY_VISIBILITY_RULE) == 1 + compactions
    assert transcript.count("Your Agent ID") == 1 + compactions


@pytest.mark.parametrize("mismatch", [False, True])
async def test_claude_only_sends_startup_again_for_a_new_session(
    tmp_path: Path, mismatch: bool
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(10), host.adapter.resident_scope():
        host.accept("first")
        first = await host.next()
        assert first.result is not None
        old = first.result.session_id
        await host.adapter.retire(AGENT)
        if mismatch:
            (host.config.provider_home / "resume-mismatch").touch()
        host.accept("follow-up")
        second = await host.next()
        assert second.result is not None

    new = second.result.session_id
    assert (new != old) is mismatch
    assert len(host.launches()) == 2 + int(mismatch)
    for session in {old, new}:
        record = (_record_dir(host.config) / f"{session}.jsonl").read_text()
        assert record.count("Notice from MMH (turn guidance)") == 1


async def test_claude_recovers_pending_standing_context_after_restart(tmp_path: Path) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(10), host.adapter.resident_scope():
        host.accept("first")
        first = await host.next()
        assert first.result is not None
        session = first.result.session_id
        path = _record_dir(host.config) / f"{session}.jsonl"
        with path.open("a", encoding="utf-8") as record:
            for number in (1, 2):
                _ = record.write(
                    json.dumps(
                        {
                            "uuid": f"compaction-{number}",
                            "sessionId": session,
                            "timestamp": "2026-12-18T00:00:00Z",
                            "type": "system",
                            "subtype": "compact_boundary",
                        }
                    )
                    + "\n"
                )
        await host.adapter.retire(AGENT)
        host.accept("after restart")
        resumed = await host.next()
        assert resumed.result is not None and resumed.result.session_id == session
        await host.adapter.retire(AGENT)
        host.accept("after delivery")
        again = await host.next()
        assert again.result is not None and again.result.session_id == session

    transcript = path.read_text()
    assert transcript.count("The harness compacted its context.") == 1
    assert transcript.count("Notice from MMH (turn guidance)") == 2
