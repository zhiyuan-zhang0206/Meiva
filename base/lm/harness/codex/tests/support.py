from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict, Unpack

from base.api_contracts.harness.arp.events import ArpEvent, UnsolicitedSink
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.base_session import SessionAuthority, SessionBinding, SessionClock
from base.lm.harness.codex import CodexConfig
from base.lm.harness.codex.frames import as_object, as_text
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.codex.tests.fake_app_server import CODEX_PID, FakeAppServer
from base.lm.harness.process import SIGKILL
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.mcp_server import StdioMcpServer


class CodexConfigOverrides(TypedDict, total=False):
    model: str | None
    reasoning_effort: str | None
    service_tier: str | None
    sandbox: str
    approval_policy: str
    approval_decision: str
    binary: str
    extra_args: tuple[str, ...]
    startup_timeout_seconds: float
    cancel_settle_seconds: float
    max_buffered_events: int
    oom_score_adj: int | None
    developer_instructions: str | None
    mcp_servers: tuple[StdioMcpServer, ...]


# meiva:note
# The text of the first input item of a `turn/start` request, so a test can assert
# what the bridge actually sent without re-declaring the request shape.
def turn_text(params: object) -> str:
    data = as_object(params)
    inputs = data.get("input")
    if not is_object_list(inputs):
        return ""
    return as_text(as_object(inputs[0]).get("text")) or "" if inputs else ""


# meiva:note
# Replay sample protocol frames into a fake server. A fixture is a JSON file of named frame groups;
# `$thread` and `$turn` stand for the ids this test's fake server hands out, so one sample works
# against any turn name.
def replay(server: FakeAppServer, fixture: str, group: str, *, turn: str | None = None) -> None:
    fixtures = Path(__file__).resolve().parent / "fixtures"
    path = next(path for path in fixtures.glob("*.json") if path.stem == fixture)
    parsed = object_of(json.loads, path.read_text())
    frames = as_object(as_object(parsed).get("frames")).get(group)
    if not is_object_list(frames):
        raise ValueError(f"fixture {fixture!r} group {group!r} is not a list of frames")
    text = json.dumps(frames)
    text = text.replace("$thread", server.thread_id).replace("$turn", turn or server.current_turn)
    replaced = object_of(json.loads, text)
    if not is_object_list(replaced):
        raise ValueError(f"replayed fixture {fixture!r} group {group!r} is not a list of frames")
    for frame in replaced:
        obj = as_object(frame)
        method = obj.get("method")
        params = obj.get("params")
        if not isinstance(method, str) or not is_object_dict(params):
            raise ValueError(f"invalid frame in fixture {fixture!r} group {group!r}: {frame!r}")
        server.emit(method, params)


class ScriptedProbe:
    def __init__(self, children: dict[int, str] | None = None) -> None:
        self.children = dict(children or {})
        self.alive: set[int] = set(self.children)
        self.tools: set[int] = set(self.children)
        self.signals: list[tuple[int, int]] = []
        self.ignores_sigterm: set[int] = set()
        self.immortal: set[int] = set()

    def descendants(self, pid: int) -> dict[int, str]:
        return dict(self.children)

    def tool_processes(self, pid: int) -> dict[int, str]:
        return {child: command for child, command in self.children.items() if child in self.tools}

    def is_alive(self, pid: int) -> bool:
        return pid in self.alive

    def started_at(self, pid: int) -> float | None:
        return 0.0 if pid in self.alive else None

    def kill(self, pid: int, sig: int) -> None:
        self.signals.append((pid, sig))
        if pid in self.immortal:
            return
        if sig == SIGKILL or pid not in self.ignores_sigterm:
            self.alive.discard(pid)

    def spawn(self, pid: int, command: str, *, tool: bool = True) -> None:
        self.children[pid] = command
        self.alive.add(pid)
        if tool:
            self.tools.add(pid)

    def reap(self, *pids: int) -> None:
        for pid in pids:
            self.alive.discard(pid)


class Harness:
    def __init__(self, session: CodexSession, server: FakeAppServer, probe: ScriptedProbe) -> None:
        self.session = session
        self.server = server
        self.probe = probe
        self.events: list[ArpEvent] = []
        self._drain: asyncio.Task[None] = asyncio.create_task(self._collect())

    async def _collect(self) -> None:
        async for event in self.session.events():
            self.events.append(event)

    def of[E: ArpEvent](self, kind: type[E]) -> list[E]:
        return [event for event in self.events if isinstance(event, kind)]

    async def wait_until(self, predicate: Callable[[], bool], *, timeout: float = 2.0) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(0.002)

    async def wait_for(
        self, predicate: Callable[[ArpEvent], bool], *, timeout: float = 2.0
    ) -> ArpEvent:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            for event in self.events:
                if predicate(event):
                    return event
            await asyncio.sleep(0.002)
        raise AssertionError(f"no matching event within {timeout}s; saw {self.events!r}")

    async def wait_for_event[E: ArpEvent](
        self,
        kind: type[E],
        predicate: Callable[[E], bool] | None = None,
        *,
        timeout: float = 2.0,
    ) -> E:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            for event in self.events:
                if isinstance(event, kind) and (predicate is None or predicate(event)):
                    return event
            await asyncio.sleep(0.002)
        raise AssertionError(f"no matching {kind.__name__} within {timeout}s; saw {self.events!r}")

    async def turn_started(self, count: int = 1, *, timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if len(self.server.turn_ids) >= count:
                return
            await asyncio.sleep(0.002)
        raise AssertionError(f"only {len(self.server.turn_ids)} turns started")

    async def stop(self) -> None:
        await self.session.close(reason="test done")
        self._drain.cancel()
        await asyncio.gather(self._drain, return_exceptions=True)


def config(tmp_path: Path, **overrides: Unpack[CodexConfigOverrides]) -> CodexConfig:
    return CodexConfig(cwd=tmp_path, **overrides)


async def start(
    tmp_path: Path,
    *,
    server: FakeAppServer | None = None,
    probe: ScriptedProbe | None = None,
    resume: str | None = None,
    agent_id: int | None = None,
    registry: FileSessionRegistry | None = None,
    unsolicited: UnsolicitedSink | None = None,
    observe_pid: bool = True,
    clock: SessionClock | None = None,
    authority: SessionAuthority | None = None,
    **config_overrides: Unpack[CodexConfigOverrides],
) -> Harness:
    fake = server if server is not None else FakeAppServer(pid=CODEX_PID if observe_pid else None)
    scripted_probe = probe if probe is not None else ScriptedProbe()
    fake.probe = scripted_probe
    if observe_pid and fake.pid is not None:
        scripted_probe.alive.add(fake.pid)
    session = CodexSession(
        config(tmp_path, **config_overrides),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(
            agent_id=agent_id,
            registry=registry,
            unsolicited=unsolicited,
            authority=authority,
        ),
        transport=fake,
        probe=scripted_probe,
        clock=clock if clock is not None else system_clock(),
    )
    await session.start(resume=resume)
    return Harness(session, fake, scripted_probe)
