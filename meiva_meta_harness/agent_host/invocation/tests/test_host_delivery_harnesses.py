"""Delivery through the real Codex and Antigravity adapters, including a rejected Codex flush."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.arp.commands import SteerCommand, TextBlock
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextUsage,
    InputInContext,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.clock import Clock
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.cancel import CancelReport
from base.lm.harness.codex import CodexConfig, JsonRpcError
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.codex.tests.fake_app_server import CODEX_PID, FakeAppServer
from base.lm.harness.codex.tests.support import ScriptedProbe, turn_text
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import BackgroundWork
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_session import (
    RecordDrain,
    Terminal,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import external_driver
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    read_delivery_batches,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_THREAD = str(UUID(int=7))
_AGY_CLI = Path(__file__).parents[1] / "provider" / "tests" / "host_agy_cli.py"
_STAMP = "2026-12-18T00:00:00Z"
_MS = 1797033600000


class _QueuedWake:
    def __init__(self, wake: asyncio.Event) -> None:
        self._wake = wake
        self._loop = asyncio.get_running_loop()

    def wake(self, agent: UUID) -> None:
        del agent
        _ = self._loop.call_soon_threadsafe(self._wake.set)


def _writes(root: Path, wake: asyncio.Event) -> HostLocalWrites:
    host_dir = root / "host"
    (host_dir / str(AGENT)).mkdir(parents=True)
    node = HostLocalNode(
        host_dir,
        host_dir / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        2,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, _QueuedWake(wake))
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _accept(writes: HostLocalWrites, text: str, delivery: InboxDelivery) -> int:
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{text}"),
            InboxKind.USER,
            text,
            delivery=delivery,
        )
    ).receipt.inbox_id


async def _wait_for(predicate: Callable[[], bool], message: str) -> None:
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(message)


async def _wait_turn(
    writes: HostLocalWrites, inbox_id: int, *, status: ProjectedTurnStatus | None = None
):
    for _ in range(500):
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            turn = read_projected_turn_for_inbox(conn, inbox_id)
        if turn is not None and (status is None or turn.status is status):
            return turn
        await asyncio.sleep(0.02)
    raise AssertionError(f"inbox #{inbox_id} was not projected")


def _row(kind: str, **payload: object) -> dict[str, object]:
    return {"type": kind, "timestamp": _STAMP, "payload": payload}


class _RolloutAppServer(FakeAppServer):
    def __init__(self, provider_home: Path, thread_id: str) -> None:
        super().__init__(thread_id=thread_id)
        self.rollout = (
            provider_home
            / "sessions"
            / "2026"
            / "12"
            / "18"
            / f"rollout-2026-12-18T00-00-00-{thread_id}.jsonl"
        )
        self.inputs: dict[str, tuple[str, str]] = {}
        self.input_blocks: dict[str, list[dict[str, object]]] = {}
        self.started_turns: list[tuple[str, str, str]] = []

    def _append(self, *rows: dict[str, object]) -> None:
        self.rollout.parent.mkdir(parents=True, exist_ok=True)
        with self.rollout.open("a", encoding="utf-8") as stream:
            for row in rows:
                _ = stream.write(json.dumps(row) + "\n")

    async def request(
        self, method: str, params: Mapping[str, object], *, timeout: float | None = None
    ) -> dict[str, object]:
        if method == "turn/start":
            if not self.rollout.exists():
                self._append(_row("session_meta", id=self.thread_id))
            self.turn_start_id = str(UUID(int=len(self.started_turns) + 10))
            result = await super().request(method, params, timeout=timeout)
            if not is_object_dict(result):
                raise AssertionError("Codex turn/start returned a malformed result")
            turn = result.get("turn")
            if not is_object_dict(turn):
                raise AssertionError("Codex turn/start returned no turn")
            turn_id = turn.get("id")
            key = params.get("clientUserMessageId")
            if not isinstance(turn_id, str) or not isinstance(key, str):
                raise AssertionError("Codex turn/start returned no identity")
            raw_blocks = params.get("input")
            if not is_object_list(raw_blocks):
                raise AssertionError("Codex turn/start received no input blocks")
            blocks: list[dict[str, object]] = []
            for block in raw_blocks:
                if is_object_dict(block):
                    blocks.append(block)
            texts = [text for block in blocks if isinstance(text := block.get("text"), str)]
            prompt = "\n\n".join(texts) or turn_text(params)
            self.inputs[turn_id] = (key, prompt)
            self.input_blocks[turn_id] = blocks
            self.started_turns.append((turn_id, key, prompt))
            self._append(
                _row(
                    "event_msg",
                    type="task_started",
                    root_turn_id=turn_id,
                    turn_id=turn_id,
                    turn_attribution={
                        "turn_id": turn_id,
                        "root_turn_id": turn_id,
                        "parent_turn_id": None,
                        "turn_trigger": None,
                    },
                )
            )
            return result
        return await super().request(method, params, timeout=timeout)

    def record_completed(self, turn_id: str, answer: str) -> None:
        key, _prompt = self.inputs[turn_id]
        self._append(
            _row(
                "response_item",
                type="message",
                role="developer",
                content=[],
                internal_chat_message_metadata_passthrough={
                    "turn_id": turn_id,
                    "content_item_kinds": [
                        "host_skills.instructions",
                        "permissions.instructions",
                    ],
                    "content_item_metadata": [
                        {"provenance": {"type": "skills"}},
                        {"provenance": {"type": "harness", "hook": False}},
                    ],
                },
            ),
            _row(
                "response_item",
                type="message",
                role="user",
                content=[],
                internal_chat_message_metadata_passthrough={
                    "turn_id": turn_id,
                    "content_item_kinds": ["environments.environment_context"],
                    "content_item_metadata": [{"provenance": {"type": "harness", "hook": False}}],
                },
            ),
            _row(
                "event_msg",
                type="item_completed",
                started_at_ms=_MS,
                completed_at_ms=_MS + 1,
                turn_id=turn_id,
                thread_id=self.thread_id,
                item={
                    "type": "UserMessage",
                    "id": f"input-{turn_id}",
                    "client_id": key,
                    "content": self.input_blocks[turn_id],
                },
            ),
            _row(
                "event_msg",
                type="item_completed",
                started_at_ms=_MS,
                completed_at_ms=_MS + 1,
                turn_id=turn_id,
                thread_id=self.thread_id,
                item={
                    "type": "AgentMessage",
                    "id": f"reply-{turn_id}",
                    "phase": "final_answer",
                    "content": [{"type": "Text", "text": f"MEIVA_DISPLAY_TO_USER\n{answer}"}],
                },
            ),
            _row(
                "event_msg",
                type="task_complete",
                turn_id=turn_id,
                root_turn_id=turn_id,
                last_agent_message=f"MEIVA_DISPLAY_TO_USER\n{answer}",
            ),
        )

    def complete_turn(self, turn_id: str, answer: str, *, flush: bool = True) -> None:
        if flush:
            self.record_completed(turn_id, answer)
        key, _prompt = self.inputs[turn_id]
        self.emit(
            "item/completed",
            {
                "threadId": self.thread_id,
                "turnId": turn_id,
                "item": {
                    "type": "userMessage",
                    "id": f"u-{key}",
                    "clientId": key,
                },
            },
        )
        self.message(f"MEIVA_DISPLAY_TO_USER\n{answer}", turn_id=turn_id)
        self.complete(turn_id=turn_id)

    async def wait_turn(self, count: int) -> tuple[str, str, str]:
        for _ in range(500):
            if len(self.started_turns) >= count:
                return self.started_turns[count - 1]
            await asyncio.sleep(0.02)
        raise AssertionError(f"Codex did not start turn {count}")


def _codex_delivery(
    root: Path, writes: HostLocalWrites, clock: Clock, server: _RolloutAppServer
) -> tuple[ProjectionReader, DeliveryService]:
    workspace, provider = root / "work", root / ".codex"
    workspace.mkdir()
    provider.mkdir()
    executable = root / "codex"
    _ = executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)
    config = HostHarnessConfig(Harness.CODEX, workspace, {"HOME": str(root)}, executable, provider)
    probe = ScriptedProbe()
    probe.alive.add(CODEX_PID)
    server.probe = probe

    def open_codex(
        config: HostHarnessConfig, clock: SessionClock, *, live_reply: bool
    ) -> CodexSession:
        del config, live_reply
        return CodexSession(
            CodexConfig(cwd=workspace),
            environ={"HOME": str(root)},
            binding=SessionBinding(),
            transport=server,
            probe=probe,
            clock=clock,
        )

    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock, open_codex=open_codex)
    driver = external_driver(writes, clock, adapter, config)
    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )
    return driver.harness.projection, delivery


async def test_codex_delivery_batches_pending_rows(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = _writes(root, wake)
    provider = root / ".codex"
    server = _RolloutAppServer(provider, _THREAD)
    clock = system_clock()
    reader, delivery = _codex_delivery(root, writes, clock, server)
    first = _accept(writes, "first codex input", InboxDelivery.QUEUE)
    second = _accept(writes, "second codex input", InboxDelivery.QUEUE)
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        turn_id, key, prompt = await server.wait_turn(1)
        assert key == combined_input_key(AGENT, [first, second])
        assert prompt.index("first codex input") < prompt.index("second codex input")
        server.complete_turn(turn_id, "codex batched answer")
        first_turn = await _wait_turn(writes, first)
        second_turn = await _wait_turn(writes, second)
        assert first_turn.turn_key == second_turn.turn_key
        assert first_turn.status is ProjectedTurnStatus.COMPLETED
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, first_turn.turn_key) == (
                first,
                second,
            )
        assert (
            await reader.read_latest_reply(AGENT, authorize=lambda _: None)
            == "codex batched answer"
        )
    finally:
        stop.set()
        wake.set()
        delivery.cancel_for_shutdown()
        await asyncio.wait_for(worker, 5)


async def test_codex_terminal_waits_for_durable_record(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake, stop = asyncio.Event(), asyncio.Event()
    writes = _writes(root, wake)
    server = _RolloutAppServer(root / ".codex", _THREAD)
    reader, delivery = _codex_delivery(root, writes, system_clock(), server)
    inbox_id = _accept(writes, "Delayed rollout", InboxDelivery.QUEUE)
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        native_turn, _key, _prompt = await server.wait_turn(1)
        await _wait_for(lambda: delivery.running_turn_id(AGENT) is not None, "Turn did not open")
        server.complete_turn(native_turn, "recorded after notification", flush=False)
        await _wait_for(lambda: delivery.running_turn_id(AGENT) is None, "Turn did not close live")
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_turn_for_inbox(conn, inbox_id) is None
        server.record_completed(native_turn, "recorded after notification")
        projected = await _wait_turn(writes, inbox_id)
        assert projected.reply_item_id is not None
        assert (
            await reader.read_latest_reply(AGENT, authorize=lambda _: None)
            == "recorded after notification"
        )
    finally:
        stop.set()
        wake.set()
        await asyncio.wait_for(worker, 5)


async def test_codex_rejected_flush_returns_the_steer_row_to_the_next_turn(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = _writes(root, wake)
    provider = root / ".codex"
    server = _RolloutAppServer(provider, _THREAD)
    clock = system_clock()
    _reader, delivery = _codex_delivery(root, writes, clock, server)
    root_id = _accept(writes, "codex root input", InboxDelivery.STEER)
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        first_turn_id, first_key, _ = await server.wait_turn(1)
        assert first_key == combined_input_key(AGENT, [root_id])
        server.steer_error = JsonRpcError(-32600, "no active turn to steer")
        steered = _accept(writes, "codex rejected steer", InboxDelivery.STEER)
        wake.set()
        await _wait_for(
            lambda: "turn/steer" in server.methods(), "Codex did not attempt turn/steer"
        )
        await _wait_for(
            lambda: delivery.running_inputs(AGENT) == (root_id,),
            "Codex rejected steer did not return to pending",
        )
        server.complete_turn(first_turn_id, "codex root answer")
        second_turn_id, second_key, second_prompt = await server.wait_turn(2)
        assert second_key == combined_input_key(AGENT, [steered])
        assert "codex rejected steer" in second_prompt
        assert first_turn_id != second_turn_id
        server.complete_turn(second_turn_id, "codex steered answer")
        root_turn = await _wait_turn(writes, root_id)
        steered_turn = await _wait_turn(writes, steered)
        assert root_turn.status is ProjectedTurnStatus.COMPLETED
        assert steered_turn.status is ProjectedTurnStatus.COMPLETED
        assert root_turn.turn_key != steered_turn.turn_key
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, root_turn.turn_key) == (root_id,)
            assert read_projected_turn_inputs(conn, steered_turn.turn_key) == (steered,)
            assert set(read_delivery_batches(conn).values()) == {
                (root_id,),
                (steered,),
            }
    finally:
        stop.set()
        wake.set()
        delivery.cancel_for_shutdown()
        await asyncio.wait_for(worker, 5)


async def test_antigravity_delivery_batches_pending_rows(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = _writes(root, wake)
    executable = root / "agy"
    _ = executable.write_text(
        f"#!{sys.executable}\n{_AGY_CLI.read_text(encoding='utf-8')}", encoding="utf-8"
    )
    executable.chmod(0o700)
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        root,
        {"HOME": str(root)},
        executable,
        root,
    )
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    driver = external_driver(writes, clock, adapter, config)
    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )
    first = _accept(writes, "first agy input", InboxDelivery.QUEUE)
    second = _accept(writes, "second agy input", InboxDelivery.QUEUE)
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        first_turn = await _wait_turn(writes, first)
        second_turn = await _wait_turn(writes, second)
        assert first_turn.turn_key == second_turn.turn_key
        assert first_turn.status is ProjectedTurnStatus.COMPLETED
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, first_turn.turn_key) == (
                first,
                second,
            )
            assert list(read_delivery_batches(conn).values()) == [(first, second)]
        reply = await driver.harness.projection.read_latest_reply(AGENT, authorize=lambda _: None)
        assert reply is not None
        assert reply.index("first agy input") < reply.index("second agy input")
        assert len((root / "launches").read_text(encoding="utf-8").splitlines()) == 1
    finally:
        stop.set()
        wake.set()
        delivery.cancel_for_shutdown()
        await asyncio.wait_for(worker, 5)


async def test_antigravity_refused_model_halts_admission_until_the_model_changes(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = _writes(root, wake)
    executable = root / "agy"
    _ = executable.write_text(
        f"#!{sys.executable}\n{_AGY_CLI.read_text(encoding='utf-8')}", encoding="utf-8"
    )
    executable.chmod(0o700)
    _ = (root / "unknown-model").write_text("gemini-3.8-flash-medium", encoding="utf-8")
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        root,
        {"HOME": str(root)},
        executable,
        root,
        model="gemini-3.8-flash",
        reasoning_effort="medium",
    )
    clock = system_clock()
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=clock)
    driver = external_driver(writes, clock, adapter, config)
    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
        admit=driver.ready,
    )
    inbox_id = _accept(writes, "hello", InboxDelivery.QUEUE)
    launches = root / "launches"
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        await _wait_for(lambda: AGENT in driver.config_halts, "the refused model did not halt")
        for _ in range(3):
            wake.set()
            await asyncio.sleep(0.1)
        assert len(launches.read_text(encoding="utf-8").splitlines()) == 1
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_for_inbox(conn, inbox_id) is None
            notes = [
                item
                for item in TimelineStoreV4().read_page(conn).items
                if item.source == "status:failed"
            ]
        assert ["Unknown model ID" in note.payload for note in notes] == [True]
        assert not await driver.ready(AGENT)
        driver.harness.settings[AGENT] = replace(config, model="gemini-4-neon")
        assert await driver.ready(AGENT)
    finally:
        stop.set()
        wake.set()
        delivery.cancel_for_shutdown()
        await asyncio.wait_for(worker, 5)


class _GapSession:
    harness: str = Harness.ANTIGRAVITY.value

    def __init__(self) -> None:
        self._events: asyncio.Queue[ArpEvent | None] = asyncio.Queue()
        self.delivered_keys: list[str] = []

    @property
    def generation(self) -> int:
        return 0

    async def start(self, *, resume: str | None = None) -> None:
        del resume

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        self.delivered_keys.extend(entry.key for entry in inputs)
        await self._events.put(
            TurnStarted(
                turn_id="agy:gap-1",
                generation=0,
                origin=TurnOrigin.INPUT,
                keys=tuple(entry.key for entry in inputs),
            )
        )

    async def confirm_in_context(self, turn_id: str, keys: Sequence[str]) -> None:
        for key in keys:
            await self._events.put(InputInContext(key=key, turn_id=turn_id, generation=0))

    async def steer(self, command: SteerCommand) -> bool:
        del command
        return True

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        await self._events.put(TurnFaulted(turn_id=turn_id or "agy:gap-1", error="interrupted"))
        return CancelReport(turn_id or "agy:gap-1", 0.0, True, (), (), 0.0, None, None)

    async def compact(self) -> None:
        return None

    def context_usage(self) -> ContextUsage | None:
        return None

    async def close(self, *, reason: str = "closed") -> None:
        del reason

    def background_work(self) -> BackgroundWork:
        return BackgroundWork(())

    def push_eof(self) -> None:
        self._events.put_nowait(None)

    async def events(self) -> AsyncGenerator[ArpEvent, None]:
        while (event := await self._events.get()) is not None:
            yield event


class _GapDriver:
    def __init__(self, session: _GapSession) -> None:
        self._session = session
        self.projected = False

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        del agent, first
        return self._session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput:
        del agent, session
        return HarnessInput(batch.key, (TextBlock("prompt"),))

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> bool:
        del agent, session, event
        return False

    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        del agent, session, terminal, submitted
        self.projected = True
        if writer_alive:
            raise ValueError("Provider record changed during projection")
        return RecordDrain(frozenset(), ambiguous=True)

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None:
        del agent, session, reason
        self._session.push_eof()


def _inbox_item(db_path: Path, store: TimelineStoreV4, inbox_id: int) -> TimelineItemV4:
    with AGENT_DB.read(db_path, timeout_s=2) as conn:
        item = store.get_item_by_inbox_id(conn, inbox_id)
    assert item is not None
    return item


def _assert_gap_settled(
    db_path: Path,
    store: TimelineStoreV4,
    user_inbox: int,
    peer_inbox: int,
    user_before_rev: str,
    peer_before_rev: str,
    published: Sequence[TimelineItemV4],
) -> None:
    user_after = _inbox_item(db_path, store, user_inbox)
    peer_after = _inbox_item(db_path, store, peer_inbox)
    with AGENT_DB.read(db_path, timeout_s=2) as conn:
        assert read_projected_turn_for_inbox(conn, user_inbox) is None
        assert read_projected_turn_for_inbox(conn, peer_inbox) is None
    assert user_after.status is TimelineItemStatus.COMPLETED
    assert int(user_after.rev) > int(user_before_rev)
    assert peer_after.status is TimelineItemStatus.COMPLETED
    assert int(peer_after.rev) > int(peer_before_rev)
    assert any(
        item.inbox_id == user_inbox and item.status is TimelineItemStatus.COMPLETED
        for item in published
    )


async def test_inbound_marks_completed_on_delivery_despite_projection_gap(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = _writes(root, wake)
    session = _GapSession()
    driver = _GapDriver(session)
    published: list[TimelineItemV4] = []
    delivery = DeliveryService(
        writes,
        system_clock(),
        driver,
        mint_selection=lambda: UUID(int=2697).hex,
        publish_item=lambda _agent, item: published.append(item),
    )
    user_inbox = _accept(writes, "rapid msg 345", InboxDelivery.STEER)
    peer_inbox = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(f"agent:{AGENT}"),
            OperationKey("node-send-v2:peer-346"),
            InboxKind.PEER,
            "peer ping 346",
            delivery=InboxDelivery.STEER,
        )
    ).receipt.inbox_id

    store = TimelineStoreV4()
    db_path = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    user_before = _inbox_item(db_path, store, user_inbox)
    peer_before = _inbox_item(db_path, store, peer_inbox)
    assert user_before.status is TimelineItemStatus.PENDING
    assert peer_before.status is TimelineItemStatus.PENDING

    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        await _wait_for(
            lambda: len(session.delivered_keys) == 1,
            "Batch was not handed to session.deliver()",
        )
        # Delivering and opening a turn must NOT mark inboxes completed before InputInContext.
        await asyncio.sleep(0.05)
        assert _inbox_item(db_path, store, user_inbox).status is TimelineItemStatus.PENDING
        assert _inbox_item(db_path, store, peer_inbox).status is TimelineItemStatus.PENDING
        await session.confirm_in_context("agy:gap-1", session.delivered_keys)
        await _wait_for(
            lambda: (
                {item.inbox_id for item in published if item.status is TimelineItemStatus.COMPLETED}
                >= {user_inbox, peer_inbox}
            ),
            "Inbound items were not marked completed on InputInContext",
        )
        # Complete the turn and wait for live record projection to fail with the gap error.
        await session._events.put(TurnFaulted(turn_id="agy:gap-1", error="gap"))
        await _wait_for(lambda: driver.projected, "Live projection did not execute")
        assert driver.projected
        _assert_gap_settled(
            db_path, store, user_inbox, peer_inbox, user_before.rev, peer_before.rev, published
        )
    finally:
        stop.set()
        wake.set()
        delivery.cancel_for_shutdown()
        await asyncio.wait_for(worker, 5)


class _OrderSession(_GapSession):
    def __init__(self) -> None:
        super().__init__()
        self.turn_count = 0
        self.turn_keys: dict[int, list[str]] = {}
        self.steered_keys: list[str] = []
        self.steer_received = asyncio.Event()

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        self.turn_count += 1
        keys = [entry.key for entry in inputs]
        self.turn_keys[self.turn_count] = keys
        await self._events.put(
            TurnStarted(
                turn_id=f"turn-{self.turn_count}",
                generation=0,
                origin=TurnOrigin.INPUT,
                keys=tuple(keys),
            )
        )

    async def steer(self, command: SteerCommand) -> bool:
        self.steered_keys.append(command.input.key)
        self.steer_received.set()
        return True


class _OrderDriver(_GapDriver):
    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain:
        del agent, session, writer_alive, terminal, submitted
        self.projected = True
        return RecordDrain(frozenset(), ambiguous=False)


class _OrderFixture:
    def __init__(self, root: Path) -> None:
        self.wake = asyncio.Event()
        self.writes = _writes(root, self.wake)
        self.session = _OrderSession()
        self.driver = _OrderDriver(self.session)
        self.published: list[TimelineItemV4] = []
        self.store = TimelineStoreV4()
        self.db_path = self.writes.node.agent_state_dir / str(AGENT) / "agent.db"
        self._counter = 0
        self.delivery = DeliveryService(
            self.writes,
            system_clock(),
            self.driver,
            mint_selection=self._mint,
            publish_item=lambda _agent, item: self.published.append(item),
        )

    def _mint(self) -> str:
        self._counter += 1
        return UUID(int=4000 + self._counter).hex

    def append_step(self, item_id: str, kind: TimelineItemKind, payload: str) -> None:
        with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = self.store.append_item(
                conn,
                TimelineItemWrite(
                    item_id=item_id,
                    kind=kind,
                    status=TimelineItemStatus.COMPLETED,
                    payload=payload,
                ),
            )

    def timeline_ids(self) -> list[str]:
        with AGENT_DB.read(self.db_path, timeout_s=2) as conn:
            return [item.item_id for item in self.store.read_page(conn, limit=50).items]

    def item_for(self, inbox_id: int) -> TimelineItemV4:
        with AGENT_DB.read(self.db_path, timeout_s=2) as conn:
            item = self.store.get_item_by_inbox_id(conn, inbox_id)
        assert item is not None
        return item

    async def wait_completed(self, inbox_id: int, message: str) -> None:
        await _wait_for(
            lambda: any(
                item.inbox_id == inbox_id and item.status is TimelineItemStatus.COMPLETED
                for item in self.published
            ),
            message,
        )


async def test_managed_steer_and_queued_inputs_promote_to_tail_on_llm_entry(
    tmp_path: Path,
) -> None:
    fx = _OrderFixture(tmp_path.resolve())
    u1 = _accept(fx.writes, "user 1", InboxDelivery.STEER)
    stop = asyncio.Event()
    worker = asyncio.create_task(fx.delivery.run_inbox(AGENT, fx.wake, stop))
    try:
        await _wait_for(lambda: fx.session.turn_count == 1, "Turn 1 did not start")
        await asyncio.sleep(0.05)
        assert fx.item_for(u1).status is TimelineItemStatus.PENDING
        await fx.session.confirm_in_context("turn-1", fx.session.turn_keys[1])
        await fx.wait_completed(u1, "Turn 1 input did not complete on InputInContext")
        fx.append_step("w1", TimelineItemKind.REASONING, "worked 1")
        u2 = _accept(fx.writes, "steer 2", InboxDelivery.STEER)
        fx.wake.set()
        _ = await asyncio.wait_for(fx.session.steer_received.wait(), 5)
        # Steer was handed to session.steer(), NOT yet in LLM context: remains pending.
        fx.append_step("w1b", TimelineItemKind.REASONING, "worked 1b")
        assert fx.item_for(u2).status is TimelineItemStatus.PENDING

        # Harness confirms steer entered LLM context: promotes strictly after w1b.
        await fx.session.confirm_in_context("turn-1", [fx.session.steered_keys[0]])
        await fx.wait_completed(u2, "Steered input did not complete on InputInContext")
        fx.append_step("w2", TimelineItemKind.REASONING, "worked 2")

        # User 3 queues while Turn 1 is still active; Turn 1 finishes with Assistant 1.
        u3 = _accept(fx.writes, "queued 3", InboxDelivery.QUEUE)
        fx.append_step("a1", TimelineItemKind.ASSISTANT_MESSAGE, "assistant 1")
        await fx.session._events.put(TurnFaulted(turn_id="turn-1", error="done"))
        await _wait_for(lambda: fx.session.turn_count == 2, "Turn 2 did not start")
        await asyncio.sleep(0.05)
        assert fx.item_for(u3).status is TimelineItemStatus.PENDING
        await fx.session.confirm_in_context("turn-2", fx.session.turn_keys[2])
        await fx.wait_completed(u3, "Queued Turn 2 input did not promote after InputInContext")
        fx.append_step("w3", TimelineItemKind.REASONING, "working 2")

        assert fx.timeline_ids() == [
            f"inbox:{u1}",
            "w1",
            "w1b",
            f"inbox:{u2}",
            "w2",
            "a1",
            f"inbox:{u3}",
            "w3",
        ]
        assert [i for i in fx.published if i.inbox_id == u2][-1].seq == fx.item_for(u2).seq
        assert [i for i in fx.published if i.inbox_id == u3][-1].seq == fx.item_for(u3).seq
    finally:
        stop.set()
        fx.wake.set()
        fx.delivery.cancel_for_shutdown()
        await asyncio.wait_for(worker, 5)
