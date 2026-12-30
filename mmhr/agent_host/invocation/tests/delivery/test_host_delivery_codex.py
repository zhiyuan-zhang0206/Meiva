"""Codex delivery against a scripted app server: batching, steering, recall and settlement."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock import Clock
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.codex import CodexConfig, JsonRpcError
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.codex.tests.fake_app_server import FakeAppServer
from base.lm.harness.codex.tests.support import ScriptedProbe, turn_text
from base.lm.system_note import context_window_key
from mmhr.agent_host.invocation.composer.tests.input_contexts import input_context
from mmhr.agent_host.invocation.composer.tests.recall_fixture import (
    DecisionServer,
    write_credentials,
    write_skill,
)
from mmhr.agent_host.invocation.external.host_harness import HostHarnessAdapter
from mmhr.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from mmhr.agent_host.invocation.external.host_projection_reads import ProjectionReader
from mmhr.agent_host.invocation.host_local import (
    HostLocalWrites,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.startup import record_observations
from mmhr.agent_host.invocation.host_runtime.tests.host_fixture import external_driver
from mmhr.agent_host.invocation.projected_turn import ProjectedTurnStatus, TurnObservation
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from mmhr.agent_host.invocation.settlement.delivery_projection import RecordProfile
from mmhr.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    read_delivery_batches,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
    record_input_keys,
)
from mmhr.agent_host.invocation.tests.delivery_fixture import (
    WAIT_S,
    accept,
    delivery_writes,
    wait_for,
    wait_turn,
)
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.timeline.v4_store import TimelineStoreV4
from mmhr.storage.schemas.agent import AGENT_DB

_THREAD = str(UUID(int=7))
_STAMP = "2026-12-18T00:00:00Z"
_MS = 1797033600000


def _row(kind: str, **payload: object) -> dict[str, object]:
    return {"type": kind, "timestamp": _STAMP, "payload": payload}


class _RolloutAppServer(FakeAppServer):
    def __init__(self, provider_home: Path, thread_id: str) -> None:
        # No real OS process backs the fake transport; otherwise HarnessProcessRecord captures
        # and signals any live host process whose PID happens to match CODEX_PID.
        super().__init__(thread_id=thread_id, pid=None)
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
        self.steered: list[tuple[str, dict[str, object]]] = []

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
        result = await super().request(method, params, timeout=timeout)
        if method == "turn/steer":
            self._note_steer(params)
        return result

    def _note_steer(self, params: Mapping[str, object]) -> None:
        key, content = params.get("clientUserMessageId"), params.get("input")
        if not isinstance(key, str) or not is_object_list(content):
            raise AssertionError("Codex turn/steer received no input")
        (block,) = content
        if not is_object_dict(block):
            raise AssertionError("Codex turn/steer received a malformed block")
        self.steered.append((key, block))

    def _user_row(
        self, turn_id: str, key: str, blocks: list[dict[str, object]]
    ) -> dict[str, object]:
        return _row(
            "event_msg",
            type="item_completed",
            started_at_ms=_MS,
            completed_at_ms=_MS + 1,
            turn_id=turn_id,
            thread_id=self.thread_id,
            item={"type": "UserMessage", "id": f"input-{key}", "client_id": key, "content": blocks},
        )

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
            self._user_row(turn_id, key, self.input_blocks[turn_id]),
            *(self._user_row(turn_id, steered, [block]) for steered, block in self.steered),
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

    def record_compaction(self) -> None:
        self._append(_row("compacted", message=""))

    def complete_item(self, turn_id: str, **item: object) -> None:
        self.emit(
            "item/completed", {"threadId": self.thread_id, "turnId": turn_id, "item": dict(item)}
        )

    def take_input(self, turn_id: str, key: str) -> None:
        self.complete_item(turn_id, type="userMessage", id=f"u-{key}", clientId=key)

    def compact_turn(self, turn_id: str) -> None:
        self.record_compaction()
        self.complete_item(turn_id, type="contextCompaction", id="compaction")

    def complete_turn(self, turn_id: str, answer: str, *, flush: bool = True) -> None:
        if flush:
            self.record_completed(turn_id, answer)
            self.steered.clear()
        self.take_input(turn_id, self.inputs[turn_id][0])
        self.message(f"MEIVA_DISPLAY_TO_USER\n{answer}", turn_id=turn_id)
        self.complete(turn_id=turn_id)

    async def wait_turn(self, count: int) -> tuple[str, str, str]:
        await wait_for(
            lambda: len(self.started_turns) >= count, f"Codex did not start turn {count}"
        )
        return self.started_turns[count - 1]


def _codex_delivery(
    root: Path,
    writes: HostLocalWrites,
    clock: Clock,
    server: _RolloutAppServer,
    decisions: DecisionServer | None = None,
) -> tuple[ProjectionReader, DeliveryService]:
    workspace, provider = root / "work", root / ".codex"
    workspace.mkdir()
    provider.mkdir()
    executable = root / "codex"
    _ = executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)
    config = HostHarnessConfig(
        Harness.CODEX,
        workspace,
        {"HOME": str(root)},
        executable,
        provider,
        meiva_home=root / "meiva-home",
        settings=prompt_settings(None if decisions is None else write_credentials(root)),
    )
    probe = ScriptedProbe()
    server.probe = probe

    def open_codex(config: HostHarnessConfig, clock: SessionClock) -> CodexSession:
        del config
        return CodexSession(
            CodexConfig(cwd=workspace),
            environ={"HOME": str(root)},
            binding=SessionBinding(),
            transport=server,
            probe=probe,
            clock=clock,
        )

    adapter = HostHarnessAdapter(
        {AGENT: config},
        writes,
        clock=clock,
        input_context=input_context(
            writes, clock, None if decisions is None else decisions.transport
        ),
        open_codex=open_codex,
    )
    driver, runtime = external_driver(writes, clock, adapter, config)
    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )
    return runtime.projection, delivery


async def test_codex_delivery_batches_pending_rows(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    provider = root / ".codex"
    server = _RolloutAppServer(provider, _THREAD)
    clock = system_clock()
    reader, delivery = _codex_delivery(root, writes, clock, server)
    first = accept(writes, "first codex input", InboxDelivery.QUEUE)
    second = accept(writes, "second codex input", InboxDelivery.QUEUE)
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        turn_id, key, prompt = await server.wait_turn(1)
        assert key == combined_input_key(AGENT, [first, second])
        assert prompt.index("first codex input") < prompt.index("second codex input")
        server.complete_turn(turn_id, "codex batched answer")
        first_turn = await wait_turn(writes, first)
        second_turn = await wait_turn(writes, second)
        assert first_turn.turn_key == second_turn.turn_key
        assert first_turn.status is ProjectedTurnStatus.COMPLETED
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, first_turn.turn_key) == (
                first,
                second,
            )
        assert await reader.read_latest_reply(AGENT) == "codex batched answer"
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


def _likes_review(question: str) -> float:
    return 0.95 if "skills.review`" in question else 0.01


async def test_codex_offers_a_skill_once_per_context_window(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    for name in ("review", "deploy"):
        write_skill(root / "meiva-home", name)
    wake, stop = asyncio.Event(), asyncio.Event()
    writes = delivery_writes(root, wake)
    server = _RolloutAppServer(root / ".codex", _THREAD)
    decisions = DecisionServer(_likes_review)
    _reader, delivery = _codex_delivery(root, writes, system_clock(), server, decisions)
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    offer, standing = "meiva.skills.review", "Conversation timezone"

    async def exchange(count: int) -> tuple[bool, bool]:
        inbox_id = accept(writes, f"Review change {count}", InboxDelivery.QUEUE)
        turn_id, _key, prompt = await server.wait_turn(count)
        server.complete_turn(turn_id, f"answer {count}")
        _ = await wait_turn(writes, inbox_id, status=ProjectedTurnStatus.COMPLETED)
        return offer in prompt, standing in prompt

    try:
        assert await exchange(1) == (True, True)
        assert await exchange(2) == (False, False)
        server.record_compaction()
        assert await exchange(3) == (True, True)
        assert await exchange(4) == (False, False)
        asked = [any("skills.review`" in text for text in texts) for texts in decisions.questions]
        assert asked == [True, False, True, False]
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


class _OpensAfterRecall(_RolloutAppServer):
    """Codex whose thread starts only once Recall has asked about the first input."""

    def __init__(self, provider_home: Path, decisions: DecisionServer) -> None:
        super().__init__(provider_home, _THREAD)
        self.decisions = decisions

    async def request(
        self, method: str, params: Mapping[str, object], *, timeout: float | None = None
    ) -> dict[str, object]:
        if method == "thread/start":
            await wait_for(lambda: bool(self.decisions.states), "Recall waited for the session")
        return await super().request(method, params, timeout=timeout)


async def test_recall_runs_while_the_session_opens(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    write_skill(root / "meiva-home", "review")
    wake, stop = asyncio.Event(), asyncio.Event()
    writes = delivery_writes(root, wake)
    decisions = DecisionServer(_likes_review)
    server = _OpensAfterRecall(root / ".codex", decisions)
    _reader, delivery = _codex_delivery(root, writes, system_clock(), server, decisions)
    _ = accept(writes, "Review the change", InboxDelivery.STEER)
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        turn_id, _key, prompt = await server.wait_turn(1)
        assert "meiva.skills.review" in prompt
        assert len(decisions.states) == 1
        server.complete_turn(turn_id, "done")
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


async def test_codex_gets_its_context_inside_the_turn_that_compacted(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake, stop = asyncio.Event(), asyncio.Event()
    writes = delivery_writes(root, wake)
    server = _RolloutAppServer(root / ".codex", _THREAD)
    _reader, delivery = _codex_delivery(root, writes, system_clock(), server)
    opening = accept(writes, "Start", InboxDelivery.STEER)
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        turn_id, opening_key, _prompt = await server.wait_turn(1)
        joined = accept(writes, "Also this", InboxDelivery.STEER)
        await wait_for(lambda: len(server.steered) == 1, "The second input did not join the turn")
        server.take_input(turn_id, server.steered[0][0])

        server.compact_turn(turn_id)
        await wait_for(lambda: len(server.steered) == 2, "The compacted turn got no context")
        key, block = server.steered[1]
        assert key == context_window_key(opening_key, 1)
        assert "Conversation timezone" in str(block["text"])
        server.take_input(turn_id, key)

        server.complete_turn(turn_id, "both done")
        for inbox_id in (opening, joined):
            _ = await wait_turn(writes, inbox_id, status=ProjectedTurnStatus.COMPLETED)
        _ = accept(writes, "Next", InboxDelivery.STEER)
        turn_id, _key, prompt = await server.wait_turn(2)
        assert "Conversation timezone" not in prompt
        server.complete_turn(turn_id, "next done")
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


async def test_codex_offers_a_skill_again_when_its_input_was_rejected(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    write_skill(root / "meiva-home", "review")
    wake, stop = asyncio.Event(), asyncio.Event()
    writes = delivery_writes(root, wake)
    server = _RolloutAppServer(root / ".codex", _THREAD)
    decisions = DecisionServer(lambda _: 0.01)
    _reader, delivery = _codex_delivery(root, writes, system_clock(), server, decisions)
    _ = accept(writes, "Start", InboxDelivery.STEER)
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        turn_id, _key, _prompt = await server.wait_turn(1)
        decisions.score = _likes_review
        server.steer_error = JsonRpcError(-32600, "no active turn to steer")
        reviewed = accept(writes, "Review this", InboxDelivery.STEER)
        await wait_for(lambda: "turn/steer" in server.methods(), "Codex did not steer")
        await wait_for(
            lambda: len(delivery.running_inputs(AGENT)) == 1, "The steer did not return to pending"
        )
        server.complete_turn(turn_id, "started")
        turn_id, _key, prompt = await server.wait_turn(2)
        assert "Review this" in prompt and "meiva.skills.review" in prompt
        server.complete_turn(turn_id, "reviewed")
        _ = await wait_turn(writes, reviewed, status=ProjectedTurnStatus.COMPLETED)
        assert server.pid is None
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


async def test_codex_terminal_waits_for_durable_record(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake, stop = asyncio.Event(), asyncio.Event()
    writes = delivery_writes(root, wake)
    server = _RolloutAppServer(root / ".codex", _THREAD)
    reader, delivery = _codex_delivery(root, writes, system_clock(), server)
    inbox_id = accept(writes, "Delayed rollout", InboxDelivery.QUEUE)
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        native_turn, _key, _prompt = await server.wait_turn(1)
        await wait_for(lambda: delivery.running_turn_id(AGENT) is not None, "Turn did not open")
        server.complete_turn(native_turn, "recorded after notification", flush=False)
        await wait_for(lambda: delivery.running_turn_id(AGENT) is None, "Turn did not close live")
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_turn_for_inbox(conn, inbox_id) is None
        server.record_completed(native_turn, "recorded after notification")
        projected = await wait_turn(writes, inbox_id)
        assert projected.reply_item_id is not None
        assert await reader.read_latest_reply(AGENT) == "recorded after notification"
    finally:
        stop.set()
        wake.set()
        await asyncio.wait_for(worker, WAIT_S)


async def test_codex_rejected_flush_returns_the_steer_row_to_the_next_turn(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    provider = root / ".codex"
    server = _RolloutAppServer(provider, _THREAD)
    clock = system_clock()
    _reader, delivery = _codex_delivery(root, writes, clock, server)
    root_id = accept(writes, "codex root input", InboxDelivery.STEER)
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        first_turn_id, first_key, _ = await server.wait_turn(1)
        assert first_key == combined_input_key(AGENT, [root_id])
        server.steer_error = JsonRpcError(-32600, "no active turn to steer")
        steered = accept(writes, "codex rejected steer", InboxDelivery.STEER)
        wake.set()
        await wait_for(lambda: "turn/steer" in server.methods(), "Codex did not attempt turn/steer")
        await wait_for(
            lambda: delivery.running_inputs(AGENT) == (root_id,),
            "Codex rejected steer did not return to pending",
        )
        server.complete_turn(first_turn_id, "codex root answer")
        second_turn_id, second_key, second_prompt = await server.wait_turn(2)
        assert second_key == combined_input_key(AGENT, [steered])
        assert "codex rejected steer" in second_prompt
        assert first_turn_id != second_turn_id
        server.complete_turn(second_turn_id, "codex steered answer")
        root_turn = await wait_turn(writes, root_id)
        steered_turn = await wait_turn(writes, steered)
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
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


async def test_codex_early_steer_uses_rollout_origin_on_hot_and_cold_paths(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake, stop = asyncio.Event(), asyncio.Event()
    writes = delivery_writes(root, wake)
    server = _RolloutAppServer(root / ".codex", _THREAD)
    clock = system_clock()
    _reader, delivery = _codex_delivery(root, writes, clock, server)
    first = accept(writes, "Open the resident session", InboxDelivery.QUEUE)
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        previous, _, _ = await server.wait_turn(1)
        server.complete_turn(previous, "Ready")
        _ = await wait_turn(writes, first)
        turn_id = str(UUID(int=30))
        server._append(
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
        server.emit(
            "turn/started",
            {
                "threadId": _THREAD,
                "turn": {"id": turn_id, "status": "inProgress", "items": []},
            },
        )
        await wait_for(
            lambda: delivery.running_turn_id(AGENT) is not None, "Native start was not read"
        )
        assert not delivery.running_inputs(AGENT)
        steered = accept(writes, "Steer before any recorded model work", InboxDelivery.STEER)
        await wait_for(lambda: len(server.steered) == 1, "Codex did not receive the steer")
        ((key, block),) = server.steered
        server.steered.clear()
        server.inputs[turn_id] = (key, "")
        server.input_blocks[turn_id] = [block]
        server.complete_turn(turn_id, "Recorded answer")
        hot = await wait_turn(writes, steered)
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            keys = record_input_keys(conn)
        cold = scan_external_record(
            ExternalRecordSource("codex", root / ".codex", root / "work"),
            _THREAD,
            keys,
            now=clock.now(),
            writer_alive=False,
        )
        assert not cold.gaps
        [recorded] = [turn for turn in cold.turns if turn.result.provider_turn_id == turn_id]
        assert hot.origin == recorded.origin == "input"
        assert hot.turn_key == recorded.turn_key
        await _assert_old_origin_converges(writes, clock, root, steered, recorded)
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


async def _assert_old_origin_converges(
    writes: HostLocalWrites, clock: Clock, root: Path, inbox_id: int, record: TurnObservation
) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        original = TimelineStoreV4().read_page(conn, limit=10)
        _ = conn.execute(
            "UPDATE host_projected_turns SET origin = 'harness' WHERE turn_key = ?",
            (record.turn_key,),
        )
    profile = RecordProfile("codex", provider_home=root / ".codex", workspace=root / "work")
    corrected = await record_observations(
        writes, clock, lambda _agent, _harness: profile, AGENT, (record,), ()
    )
    assert not corrected.gaps
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
        assert turn is not None and turn.origin == record.origin
        assert TimelineStoreV4().read_page(conn, limit=10) == original
