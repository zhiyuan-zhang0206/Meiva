"""An update that replaces the CLI of a running session, and the turn that follows it."""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.cli_files import FileIdentity, running_binary
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import external_driver
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.invocation.tests.delivery_fixture import (
    accept,
    delivery_writes,
    wait_for,
    wait_turn,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

_FAKE_CLI = Path(__file__).with_name("fake_codex_cli.py")


def _install(path: Path) -> None:
    """Put the CLI at `path` the way an updater does: a new file takes the name of the old one."""
    staged = path.with_name(f"{path.name}.new")
    _ = staged.write_text(f"#!{sys.executable}\n{_FAKE_CLI.read_text(encoding='utf-8')}", "utf-8")
    staged.chmod(0o700)
    _ = staged.replace(path)


class _Lane:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.wake = asyncio.Event()
        self.writes = delivery_writes(root, self.wake)
        self.versions = root / "versions"
        self.versions.mkdir()
        _install(self.versions / "1")
        self.command = root / "codex"
        self.command.symlink_to(self.versions / "1")
        (root / ".codex").mkdir()
        config = HostHarnessConfig(
            Harness.CODEX,
            root,
            {"HOME": str(root)},
            self.command,
            root / ".codex",
            meiva_home=root / "meiva-home",
            settings=prompt_settings(),
        )
        clock = system_clock()
        context = input_context(self.writes, clock)
        adapter = HostHarnessAdapter(
            {AGENT: config}, self.writes, clock=clock, input_context=context
        )
        self.delivery = DeliveryService(
            self.writes,
            clock,
            external_driver(self.writes, clock, adapter, config),
            mint_selection=lambda: UUID(int=123).hex,
            sender_lookup=lambda _agent: lambda _uuid: (None, None),
        )

    def opened(self) -> list[str]:
        log = self.root / "opened"
        return log.read_text(encoding="utf-8").split() if log.exists() else []

    def send(self, text: str) -> int:
        return accept(self.writes, text, InboxDelivery.QUEUE)

    async def answer(self, text: str) -> None:
        _ = await wait_turn(self.writes, self.send(text), status=ProjectedTurnStatus.COMPLETED)
        await wait_for(lambda: not self.delivery.busy(AGENT), "the turn did not end")

    def system_notes(self) -> list[str]:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            facts = read_inbound_facts(conn, AGENT, after_id=0, limit=64)
        return [fact.content for fact in facts if fact.receipt.principal.value == "system"]


@asynccontextmanager
async def _running(tmp_path: Path) -> AsyncGenerator[_Lane]:
    lane, stop = _Lane(tmp_path.resolve()), asyncio.Event()
    worker = asyncio.create_task(lane.delivery.run_inbox(AGENT, lane.wake, stop))
    try:
        yield lane
    finally:
        stop.set()
        lane.delivery.wake_all()
        await asyncio.wait_for(worker, 20)


async def test_the_next_turn_resumes_the_session_on_the_replaced_cli(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:
        await lane.answer("first")
        await lane.answer("second")
        assert lane.opened() == ["thread/start"]
        _install(lane.versions / "1")
        await lane.answer("third")
        assert lane.opened() == ["thread/start", "thread/resume"]
        await lane.answer("fourth")
        assert lane.opened() == ["thread/start", "thread/resume"]
        assert lane.system_notes() == []


async def test_a_new_version_beside_the_running_one_keeps_the_session(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:
        await lane.answer("first")
        _install(lane.versions / "2")
        lane.command.unlink()
        lane.command.symlink_to(lane.versions / "2")
        await lane.answer("second")
        assert lane.opened() == ["thread/start"]


async def test_a_running_turn_ends_before_the_session_reopens(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:
        held = lane.send("fixture-hold")
        await wait_for(lambda: lane.delivery.running_inbox(AGENT) == held, "the turn did not start")
        _install(lane.versions / "1")
        queued = lane.send("queued")
        await asyncio.sleep(0.3)
        assert lane.delivery.running_inbox(AGENT) == held
        assert lane.opened() == ["thread/start"]
        (lane.root / "release").touch()
        _ = await wait_turn(lane.writes, held, status=ProjectedTurnStatus.COMPLETED)
        _ = await wait_turn(lane.writes, queued, status=ProjectedTurnStatus.COMPLETED)
        assert lane.opened() == ["thread/start", "thread/resume"]


async def test_background_work_ends_and_the_agent_is_told(tmp_path: Path) -> None:
    async with _running(tmp_path) as lane:
        await lane.answer("fixture-background")
        assert [item.description for item in lane.delivery.schedule_work(AGENT)]
        _install(lane.versions / "1")
        await asyncio.sleep(0.3)
        assert lane.opened() == ["thread/start"]
        await lane.answer("next")
        assert lane.opened() == ["thread/start", "thread/resume"]
        (note,) = lane.system_notes()
        assert "Your harness session ended" in note
        assert "a dev server" in note


@pytest.mark.parametrize("replaced", ["launcher", "binary"])
@pytest.mark.parametrize("start", ['exec "$0.binary" "$@"', '"$0.binary" "$@"; exit $?'])
def test_both_the_launcher_and_the_binary_it_starts_are_watched(
    tmp_path: Path, start: str, replaced: str
) -> None:
    # Any native program would do, but macOS kills a copy of one of its own.
    python = Path(sys.executable).resolve()
    home = {"PYTHONHOME": sys.base_prefix, "LD_LIBRARY_PATH": f"{sys.base_prefix}/lib"}
    paths = {"launcher": tmp_path / "launcher", "binary": tmp_path / "launcher.binary"}
    _ = shutil.copy(python, paths["binary"])
    _ = paths["launcher"].write_text(f"{start}\n", encoding="utf-8")
    real = paths["binary"].resolve()
    with subprocess.Popen(
        ["/bin/sh", "./launcher", "-c", "import time; time.sleep(300)"],
        cwd=tmp_path,
        env=home,
        start_new_session=True,
    ) as process:
        try:
            running = running_binary(process.pid)
            for _ in range(250):
                if running is not None and running.path == real:
                    break
                time.sleep(0.02)
                running = running_binary(process.pid)
            assert running is not None
            assert running.path == real
            files = {"launcher": FileIdentity.of(paths["launcher"]), "binary": running}
            assert not any(file.replaced for file in files.values())
            staged = Path(shutil.copy(paths[replaced], tmp_path / "new"))
            _ = staged.replace(paths[replaced])
            assert [name for name, file in files.items() if file.replaced] == [replaced]
            paths[replaced].unlink()
            assert files[replaced].replaced
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
