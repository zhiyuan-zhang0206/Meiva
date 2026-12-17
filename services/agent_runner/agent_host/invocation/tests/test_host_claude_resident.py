import asyncio
import re
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from uuid import UUID

import psutil

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from services.agent_runner.agent_host.invocation.external.host_claude_resident import (
    background_input_text,
)
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnRecord,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.sdk_tools import HostToolLaunch

_STOPPED = "The host closed the Claude Code process of this session"
_CLI = Path(__file__).parents[1] / "provider" / "tests" / "host_claude_cli.py"


class _Wake:
    def __init__(self) -> None:
        self.woken = asyncio.Event()

    def wake(self, agent: UUID) -> None:
        assert agent == AGENT
        self.woken.set()


def _activate(home: Path, wake: _Wake) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = HostLocalNode(home, home / "node.db", log, "mini", False, 2, Lock())
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, wake)
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    return writes


def _claude(root: Path) -> HostHarnessConfig:
    workspace, provider = root / "work", root / "provider"
    workspace.mkdir()
    provider.mkdir()
    stub = root / "claude"
    _ = stub.write_text(f"#!{sys.executable}\n{_CLI.read_text(encoding='utf-8')}", encoding="utf-8")
    stub.chmod(0o700)
    return HostHarnessConfig(Harness.CLAUDE_CODE, workspace, {"HOME": str(root)}, stub, provider)


def _record_dir(config: HostHarnessConfig) -> Path:
    return config.provider_home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(config.workspace))


def _launches(config: HostHarnessConfig) -> list[str]:
    return (config.provider_home / "launches").read_text(encoding="utf-8").splitlines()


async def _next(executor: HostTurnExecutor, wake: _Wake) -> HostTurnRecord:
    while (record := await executor.run_next(AGENT)) is None:
        wake.woken.clear()
        _ = await wake.woken.wait()
    assert record.status is HostTurnStatus.COMPLETED and record.result is not None
    return record


async def test_background_work_outlives_its_turn_and_reports_back(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    host = root / "host"
    host.mkdir()
    wake = _Wake()
    writes = _activate(host, wake)
    config = _claude(root)
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)

    def accept(text: str) -> None:
        sender = OriginPrincipal(f"agent:{OTHER_AGENT}")
        _ = writes.accept(InboundRequest(AGENT, 0, sender, OperationKey(text), "chat", text))

    async with asyncio.timeout(30), adapter.resident_scope():
        accept("fixture background task")
        first = await _next(executor, wake)
        assert first.result is not None
        session = first.result.session_id
        (pid,) = {int(line.split()[2]) for line in _launches(config)}
        assert psutil.pid_exists(pid), "the turn must not stop the CLI that runs its sub-agent"
        assert adapter.schedule_work(AGENT, first.generation)

        accept("while it runs")
        second = await _next(executor, wake)
        assert second.result is not None and second.result.session_id == session
        assert await adapter.read_reply(AGENT, second.result) == "reply 2: while it runs"
        assert len(_launches(config)) == 1, "a foreground input reuses the kept process"

        (_record_dir(config) / "release-background-fixture").touch()
        report = await _next(executor, wake)
        assert report.result is not None and report.result.session_id == session
        reply = await adapter.read_reply(AGENT, report.result)
        assert background_input_text("background fixture done") in reply

        while adapter.schedule_work(AGENT, first.generation) or psutil.pid_exists(pid):
            await asyncio.sleep(0.05)


async def test_a_turn_without_background_work_closes_its_cli(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    host = root / "host"
    host.mkdir()
    wake = _Wake()
    writes = _activate(host, wake)
    config = _claude(root)
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)

    async with asyncio.timeout(30), adapter.resident_scope():
        sender = OriginPrincipal(f"agent:{OTHER_AGENT}")
        _ = writes.accept(InboundRequest(AGENT, 0, sender, OperationKey("a"), "chat", "plain"))
        record = await _next(executor, wake)
        (pid,) = {int(line.split()[2]) for line in _launches(config)}
        assert not psutil.pid_exists(pid)
        assert adapter.schedule_work(AGENT, record.generation) == ()


async def test_closing_the_host_tells_the_agent_its_background_work_stopped(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    host = root / "host"
    host.mkdir()
    wake = _Wake()
    writes = _activate(host, wake)
    config = _claude(root)
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)
    sender = OriginPrincipal(f"agent:{OTHER_AGENT}")
    request = InboundRequest(AGENT, 0, sender, OperationKey("b"), "chat", "fixture background task")

    async with asyncio.timeout(30):
        async with adapter.resident_scope():
            _ = writes.accept(request)
            first = await _next(executor, wake)
            (pid,) = {int(line.split()[2]) for line in _launches(config)}
            assert adapter.schedule_work(AGENT, first.generation)
            wake.woken.clear()
        assert not psutil.pid_exists(pid), "closing the host stops the kept CLI and its work"
        assert wake.woken.is_set(), "the stopped work is reported to the agent's inbox"
        async with adapter.resident_scope():
            notice = await _next(executor, wake)
            assert notice.result is not None
            assert _STOPPED in await adapter.read_reply(AGENT, notice.result)


class _Registrations:
    """Records the SDK registrations the provider opens and closes, in order."""

    def __init__(self) -> None:
        self.events: list[tuple[str, int | None]] = []

    def tools(self, _turn: HostTurnInput, config: HostHarnessConfig) -> HostToolLaunch:
        python = Path(sys.executable)
        return HostToolLaunch(
            config.workspace / "sdk.sock",
            python,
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


async def test_the_sdk_registration_lives_as_long_as_the_kept_cli(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    host = root / "host"
    host.mkdir()
    wake = _Wake()
    writes = _activate(host, wake)
    config = _claude(root)
    clock = system_clock()
    registrations = _Registrations()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, register_tools=registrations.tools
    )
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)

    def accept(text: str) -> None:
        sender = OriginPrincipal(f"agent:{OTHER_AGENT}")
        _ = writes.accept(InboundRequest(AGENT, 0, sender, OperationKey(text), "chat", text))

    async with asyncio.timeout(30), adapter.resident_scope():
        accept("fixture background task")
        first = await _next(executor, wake)
        (pid,) = {int(line.split()[2]) for line in _launches(config)}
        assert registrations.events == [("open", pid)], "the settled turn keeps the CLI's SDK"
        accept("while it runs")
        _ = await _next(executor, wake)
        assert registrations.events == [("open", pid)], "a later input reuses the registration"

        (_record_dir(config) / "release-background-fixture").touch()
        _ = await _next(executor, wake)
        while adapter.schedule_work(AGENT, first.generation) or psutil.pid_exists(pid):
            await asyncio.sleep(0.05)
        while len(registrations.events) % 2:
            await asyncio.sleep(0.05)
        assert registrations.events[:2] == [("open", pid), ("close", pid)]
        opened = [event for kind, event in registrations.events if kind == "open"]
        closed = [event for kind, event in registrations.events if kind == "close"]
        assert opened == closed, "every CLI's registration closes with its process"
