"""A new session opens only after the harness process of an earlier Host is gone."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from base.host.env.harness.owned_tree import OwnedTreeSurvivedError
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external import harness_process
from meiva_meta_harness.agent_host.invocation.external.harness_process import HarnessProcessRecord
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.harness_process_store import read_harness_process
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import external_driver
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from meiva_meta_harness.agent_host.invocation.tests.delivery_fixture import (
    accept,
    delivery_writes,
    wait_for,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AGY_CLI = Path(__file__).parents[1] / "provider" / "tests" / "host_agy_cli.py"

# Answers the opening requests of `claude` and `codex` and then only reads.
_IDLE_CLI = """
import json, os, sys
for line in sys.stdin:
    frame = json.loads(line)
    if frame.get("type") == "control_request":
        reply = {"subtype": "success", "request_id": frame["request_id"], "response": {}}
        print(json.dumps({"type": "control_response", "response": reply}), flush=True)
    elif "id" in frame:
        thread = {"id": "00000000-0000-0000-0000-000000000007", "cwd": os.getcwd()}
        print(json.dumps({"id": frame["id"], "result": {"thread": thread}}), flush=True)
"""


class _Lane:
    def __init__(self, root: Path, harness: Harness) -> None:
        self.wake = asyncio.Event()
        self.writes: HostLocalWrites = delivery_writes(root, self.wake)
        executable = root / "cli"
        agy = harness is Harness.ANTIGRAVITY
        cli = _AGY_CLI.read_text(encoding="utf-8") if agy else _IDLE_CLI
        _ = executable.write_text(
            f"#!{sys.executable}\nopen({str(root / 'opened')!r}, 'a').write('x')\n"
            + cli.replace("from __future__ import annotations\n", ""),
            encoding="utf-8",
        )
        executable.chmod(0o700)
        config = HostHarnessConfig(
            harness,
            root,
            {"HOME": str(root)},
            executable,
            root,
            meiva_home=Path("/meiva-home"),
            settings=prompt_settings(),
        )
        clock = system_clock()
        adapter = HostHarnessAdapter(
            {AGENT: config},
            self.writes,
            clock=clock,
            input_context=input_context(self.writes, clock),
        )
        self.driver = external_driver(self.writes, clock, adapter, config)
        self.delivery = DeliveryService(
            self.writes,
            clock,
            self.driver,
            mint_selection=lambda: UUID(int=123).hex,
            sender_lookup=lambda _agent: lambda _uuid: (None, None),
        )

    def recorded_pid(self) -> int | None:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            tree = read_harness_process(conn)
        return None if tree is None else tree.pid

    def notes(self) -> list[str]:
        db = self.writes.node.agent_state_dir / str(AGENT) / "agent.db"
        with AGENT_DB.read(db, timeout_s=2) as conn:
            items = TimelineStoreV4().read_page(conn).items
        return [str(item.payload) for item in items if item.source == "status:failed"]

    def completed(self, inbox_id: int) -> bool:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            turn = read_projected_turn_for_inbox(conn, inbox_id)
        return turn is not None and turn.status is ProjectedTurnStatus.COMPLETED

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        stop = asyncio.Event()
        worker = asyncio.create_task(self.delivery.run_inbox(AGENT, self.wake, stop))
        try:
            yield
        finally:
            stop.set()
            self.wake.set()
            self.delivery.wake_all()
            await asyncio.wait_for(worker, 10)


@pytest.mark.parametrize("harness", [Harness.ANTIGRAVITY, Harness.CODEX, Harness.CLAUDE_CODE])
async def test_every_harness_stops_the_recorded_process_and_records_its_own(
    tmp_path: Path, harness: Harness
) -> None:
    lane = _Lane(tmp_path.resolve(), harness)
    with subprocess.Popen(["/bin/sleep", "300"]) as old:
        try:
            HarnessProcessRecord(lane.writes).install(AGENT, old.pid)
            _ = accept(lane.writes, "hello", InboxDelivery.QUEUE)
            async with lane.running():
                await wait_for(
                    lambda: lane.recorded_pid() not in (None, old.pid), "no new process recorded"
                )
                assert old.poll() is not None
            assert lane.recorded_pid() is None
        finally:
            old.kill()


async def test_a_kill_needs_no_shared_thread_no_lock_and_no_consent(tmp_path: Path) -> None:
    """The lanes that wait for their harness to end can hold every shared worker thread, and a
    write that hangs holds the commit gate of the whole Host."""
    lane, gone = _Lane(tmp_path.resolve(), Harness.CODEX), Event()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(1))
    stubborn = "trap '' TERM; echo ready; while :; do sleep 1; done"
    # A fixed command.
    with subprocess.Popen(["/bin/sh", "-c", stubborn], stdout=subprocess.PIPE) as old:  # noqa: S603
        try:
            assert old.stdout is not None and old.stdout.readline() == b"ready\n"
            lane.driver.processes.install(AGENT, old.pid)
            waiting = asyncio.ensure_future(asyncio.to_thread(gone.wait, 10))
            with lane.writes.node.commit_gate:
                async with asyncio.timeout(3):
                    await lane.driver.kill_harness(AGENT)
                assert old.poll() == -signal.SIGKILL
            gone.set()
            assert await waiting
            assert lane.recorded_pid() == old.pid
            lane.driver.processes.reap(AGENT)
            assert lane.recorded_pid() is None
        finally:
            old.kill()


async def test_a_process_that_does_not_stop_keeps_the_session_closed_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    lane = _Lane(root, Harness.ANTIGRAVITY)

    def survive(*_args: object, **_kwargs: object) -> None:
        raise OwnedTreeSurvivedError(4242, (4242, 4243))

    with subprocess.Popen(["/bin/sleep", "300"]) as old:
        try:
            HarnessProcessRecord(lane.writes).install(AGENT, old.pid)
            first = accept(lane.writes, "first", InboxDelivery.QUEUE)
            async with lane.running():
                with monkeypatch.context() as patch:
                    patch.setattr(harness_process, "stop_owned_tree", survive)
                    # The queue sweep of a Host wakes the lane like this.
                    for _ in range(50):
                        lane.wake.set()
                        await asyncio.sleep(0.02)
                    [note] = lane.notes()
                    assert "still running (PID 4242, 4243)" in note
                    assert not (root / "opened").exists()
                    assert lane.recorded_pid() == old.pid
                second = accept(lane.writes, "second", InboxDelivery.QUEUE)
                await wait_for(
                    lambda: lane.completed(first) and lane.completed(second),
                    "the queued messages were not delivered",
                )
                assert old.poll() is not None
                assert lane.notes() == [note]
        finally:
            old.kill()
