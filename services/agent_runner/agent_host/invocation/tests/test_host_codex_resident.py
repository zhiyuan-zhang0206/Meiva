import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness import HarnessInput
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.codex import CodexConfig
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.codex.tests.fake_app_server import CODEX_PID, FakeAppServer
from base.lm.harness.codex.tests.support import ScriptedProbe
from base.lm.system_note import context_window_note
from services.agent_runner.agent_host.invocation.external.host_harness import HostHarnessAdapter
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.external.host_residents import HostResidents
from services.agent_runner.agent_host.invocation.external.resident_policy import ResidentPolicy
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.provider.context_window import WindowRequest
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    HostHarnessOutcome,
)
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps

_THREAD = str(UUID(int=7))
_WORKER = 5001


class _Server(FakeAppServer):
    """A real app-server ends its `unified_exec` commands when its stdin ends."""

    async def close(self) -> None:
        if self.probe is not None:
            self.probe.reap(_WORKER)
        await super().close()


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


@dataclass
class _Codex:
    writes: HostLocalWrites
    config: HostHarnessConfig
    server: _Server
    probe: ScriptedProbe
    now: list[float]
    executor: HostTurnExecutor
    residents: HostResidents = field(init=False)

    def open(
        self, config: HostHarnessConfig, clock: SessionClock, *, live_reply: bool
    ) -> CodexSession:
        del live_reply
        settings = CodexConfig(cwd=config.workspace)
        return CodexSession(
            settings,
            environ={"CODEX_HOME": str(config.provider_home)},
            binding=SessionBinding(),
            transport=self.server,
            probe=self.probe,
            clock=clock,
        )

    async def turn(
        self,
        key: str,
        resume: str | None,
        answer: Callable[[], Awaitable[None]],
        *,
        window: WindowRequest | None = None,
    ) -> HostHarnessOutcome:
        work = ProviderWorkSteps(_ignore_step, clock=system_clock().now)
        running = asyncio.create_task(
            self.residents.run(
                AGENT,
                self.config,
                HarnessInput.of(key, f"input {key}"),
                resume,
                draft=None,
                work=work,
                steering=None,
                window=window,
            )
        )
        started = len(self.server.turn_ids)
        while len(self.server.turn_ids) == started:
            await asyncio.sleep(0.01)
        self.server.emit(
            "item/completed",
            {
                "threadId": _THREAD,
                "turnId": self.server.current_turn,
                "item": {"type": "userMessage", "id": f"u-{key}", "clientId": key},
            },
        )
        await answer()
        return await running

    async def plain(self) -> None:
        self.server.message("done")
        self.server.complete()

    async def starting_work(self) -> None:
        self.server.command_started(item_id="call-1", command="sleep 3917")
        self.probe.spawn(_WORKER, "sleep 3917")
        await self.plain()

    def write_rollout(self, *rows: dict[str, object]) -> Path:
        day = self.config.provider_home / "sessions" / "2026" / "12" / "18"
        day.mkdir(parents=True, exist_ok=True)
        row = {
            "type": "session_meta",
            "timestamp": "2026-12-18T00:00:00Z",
            "payload": {"id": _THREAD},
        }
        name = f"rollout-2026-12-18T00-00-00-{_THREAD}.jsonl"
        path = day / name
        _ = path.write_text(
            "".join(json.dumps(item) + "\n" for item in (row, *rows)), encoding="utf-8"
        )
        return path

    def inbounds(self) -> list[tuple[str, str]]:
        page = ProjectionReader(self.writes).read_candidates(
            AGENT,
            cursor=None,
            descending=False,
            limit=64,
            authorize=None,
            replay_work=False,
        )
        return [
            (e.fact.receipt.principal.value, e.fact.content)
            for e in page
            if isinstance(e, ProjectedTimelineEntry)
        ]


def _host(tmp_path: Path) -> _Codex:
    root = tmp_path.resolve()
    (root / "host" / str(AGENT)).mkdir(parents=True)
    node = HostLocalNode(
        root / "host",
        root / "host" / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        2,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    workspace, provider = root / "work", root / "provider"
    workspace.mkdir()
    provider.mkdir()
    config = HostHarnessConfig(
        Harness.CODEX, workspace, {"HOME": str(root)}, root / "codex", provider
    )
    server = _Server(thread_id=_THREAD)
    probe = ScriptedProbe()
    server.probe = probe
    probe.alive.add(CODEX_PID)
    now = [0.0]
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    executor = HostTurnExecutor(writes, adapter.run_turn, clock.now, adapter.read_reply)
    host = _Codex(writes, config, server, probe, now, executor)
    host.residents = HostResidents(
        writes,
        clock,
        policy=ResidentPolicy(idle_ttl_seconds=60.0),
        monotonic=lambda: now[0],
        open_codex=host.open,
    )
    return host


async def test_a_codex_app_server_outlives_its_turn_while_it_holds_background_work(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(10), host.residents.closing(), asyncio.TaskGroup() as tasks:
        host.residents.bind(tasks)
        first = await host.turn("first", None, host.starting_work)
        assert (first.status, first.session_id) == ("completed", _THREAD), first
        host.now[0] = 3600.0
        await host.residents.sweep()
        assert not host.server.closed, "background work exempts the app-server from the TTL"

        _ = host.write_rollout()
        second = await host.turn("second", _THREAD, host.plain)
        assert (second.status, second.session_id) == ("completed", _THREAD), second
        assert second.codex_floor is not None, "a later turn is proved from a floor"
        assert host.server.methods().count("initialize") == 1, "one app-server for both turns"

        host.server.command_completed(item_id="call-1")
        host.probe.reap(_WORKER)
        await asyncio.sleep(0)
        host.now[0] = 3630.0
        await host.residents.sweep()
        assert not host.server.closed, "an idle app-server stays within the TTL"
        host.now[0] = 3700.0
        await host.residents.sweep()
        assert host.server.closed, "an idle app-server past the TTL is closed"
        host.residents.bind(None)
    assert not any(who == "system" for who, _ in host.inbounds()), "nothing was stopped"


async def test_closing_a_codex_app_server_that_holds_work_notes_what_stopped(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(10), host.residents.closing(), asyncio.TaskGroup() as tasks:
        host.residents.bind(tasks)
        outcome = await host.turn("first", None, host.starting_work)
        assert outcome.status == "completed", outcome
        await host.residents.retire(AGENT)
        assert host.server.closed
        host.residents.bind(None)
    notes = [text for who, text in host.inbounds() if who == "system"]
    assert len(notes) == 1 and "sleep 3917" in notes[0], notes


async def test_a_codex_app_server_that_died_reopens_on_the_same_thread(tmp_path: Path) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(10), host.residents.closing(), asyncio.TaskGroup() as tasks:
        host.residents.bind(tasks)
        _ = await host.turn("first", None, host.plain)
        await host.server.close()
        while host.residents.resident_pid(AGENT) is not None:
            await asyncio.sleep(0.01)
        host.server = _fresh_server(host)
        _ = host.write_rollout()
        second = await host.turn("second", _THREAD, host.plain)
        assert (second.status, second.session_id) == ("completed", _THREAD), second
        assert ("thread/resume", _THREAD) in [
            (method, params.get("threadId")) for method, params in host.server.requests
        ]
        await host.residents.close()
        host.residents.bind(None)


def _fresh_server(host: _Codex) -> _Server:
    server = _Server(thread_id=_THREAD, resume_cwd=str(host.config.workspace))
    host.probe = server.probe = ScriptedProbe()
    host.probe.alive.add(CODEX_PID)
    return server


async def _ignore_step(_step: object) -> None:
    return None


async def test_an_interrupt_ends_the_codex_turn_in_band_and_keeps_its_background_work(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    async with asyncio.timeout(10), host.residents.closing(), asyncio.TaskGroup() as tasks:
        host.residents.bind(tasks)
        _ = await host.turn("first", None, host.starting_work)
        host.server.on_interrupt = lambda: host.server.complete(status="interrupted")
        _ = host.write_rollout()

        async def interrupt() -> None:
            assert host.residents.interrupt(AGENT), "the resident takes the interrupt in band"

        stopped = await host.turn("second", _THREAD, interrupt)
        assert stopped.status == "interrupted", stopped
        assert not host.server.closed, "the app-server stays"
        assert host.residents.schedule_work(AGENT), "its background work keeps running"
        await host.residents.close()
        host.residents.bind(None)


async def test_codex_steers_window_context_without_reserving_an_inbox_input(tmp_path: Path) -> None:
    host = _host(tmp_path)

    async def render(revision: int) -> str:
        return (
            context_window_note(revision, "Standing memory and visibility.")
            if revision
            else "Standing guidance."
        )

    async def compact() -> None:
        server = host.server
        for revision in (1, 2):
            server.emit(
                "item/completed",
                {
                    "threadId": _THREAD,
                    "turnId": server.current_turn,
                    "item": {"type": "contextCompaction", "id": f"compaction-{revision}"},
                },
            )
            while server.methods().count("turn/steer") < revision:
                await asyncio.sleep(0.01)
            last = next(
                params for method, params in reversed(server.requests) if method == "turn/steer"
            )
            blocks = last["input"]
            assert is_object_list(blocks)
            assert blocks == [{"type": "text", "text": await render(revision)}]
            server.emit(
                "item/completed",
                {
                    "threadId": _THREAD,
                    "turnId": server.current_turn,
                    "item": {
                        "type": "userMessage",
                        "id": f"context-{revision}",
                        "clientId": last["clientUserMessageId"],
                    },
                },
            )
        await host.plain()

    async with asyncio.timeout(10), host.residents.closing(), asyncio.TaskGroup() as tasks:
        host.residents.bind(tasks)
        window = WindowRequest(render, prefilled=False)
        first = await host.turn("first", None, compact, window=window)
        assert first.input_keys == ("first",)
        _ = host.write_rollout()
        followup = await host.turn("follow-up", _THREAD, host.plain, window=window)
        assert followup.input_keys == ("follow-up",)
        starts = [
            params["input"] for method, params in host.server.requests if method == "turn/start"
        ]
        assert "Standing guidance." in str(starts[0])
        assert "Standing" not in str(starts[1])
        assert host.server.methods().count("turn/steer") == 2
        await host.residents.close()
        host.residents.bind(None)


async def test_codex_recovers_pending_standing_context_from_rollout(tmp_path: Path) -> None:
    host = _host(tmp_path)
    boundary: dict[str, object] = {
        "type": "compacted",
        "timestamp": "2026-12-18T00:00:00Z",
        "payload": {"message": "compaction summary"},
    }
    path = host.write_rollout(boundary, boundary)

    async def render(revision: int) -> str:
        assert revision > 0
        return context_window_note(revision, "Standing memory and visibility.")

    async with asyncio.timeout(10), host.residents.closing(), asyncio.TaskGroup() as tasks:
        host.residents.bind(tasks)
        window = WindowRequest(render, prefilled=False)
        resumed = await host.turn("after-restart", _THREAD, host.plain, window=window)
        assert resumed.input_keys == ("after-restart",)
        starts = [
            params["input"] for method, params in host.server.requests if method == "turn/start"
        ]
        assert is_object_list(starts[0])
        first = starts[0][0]
        assert is_object_dict(first)
        assert "Standing memory and visibility." in str(first)
        delivered = {
            "type": "event_msg",
            "timestamp": "2026-12-18T00:00:00Z",
            "payload": {
                "type": "item_completed",
                "turn_id": host.server.current_turn,
                "started_at_ms": 1797033600000,
                "completed_at_ms": 1797033600001,
                "item": {
                    "type": "UserMessage",
                    "id": "after-restart-input",
                    "client_id": "after-restart",
                    "content": [first],
                },
            },
        }
        with path.open("a", encoding="utf-8") as record:
            _ = record.write(json.dumps(delivered) + "\n")
        await host.residents.retire(AGENT)
        following = await host.turn("ordinary", _THREAD, host.plain, window=window)
        assert following.input_keys == ("ordinary",)
        starts = [
            params["input"] for method, params in host.server.requests if method == "turn/start"
        ]
        assert "Standing memory and visibility." not in str(starts[1])
        await host.residents.close()
        host.residents.bind(None)


async def test_codex_context_usage_reaches_the_agent_meter(tmp_path: Path) -> None:
    host = _host(tmp_path)

    async def with_usage() -> None:
        host.server.usage(input_tokens=120, output_tokens=30, model_context_window=200_000)
        await host.plain()

    async with asyncio.timeout(10), host.residents.closing(), asyncio.TaskGroup() as tasks:
        host.residents.bind(tasks)
        outcome = await host.turn("meter", None, with_usage)
        assert outcome.status == "completed", outcome
        reading = host.residents.context_usage(AGENT)
        assert reading is not None
        assert (reading.used_tokens, reading.window_tokens) == (150, 200_000)
        await host.residents.close()
        host.residents.bind(None)
