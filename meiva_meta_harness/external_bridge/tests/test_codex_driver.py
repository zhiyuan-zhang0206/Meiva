from __future__ import annotations

import asyncio
import json
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from typing import cast

from base.api_contracts.external_bridge.wire import BridgeStatus
from base.lm.harness.codex.daemon_transport import DaemonAppServer
from base.lm.harness.codex.desktop import DesktopSession
from base.lm.harness.codex.frames import JsonObject
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from meiva_meta_harness.external_bridge.core.codex_driver import CodexDriver
from meiva_meta_harness.external_bridge.core.codex_reading import CodexReading
from meiva_meta_harness.external_bridge.core.codex_rollout_settings import CodexRolloutSettings


class _FakeTransport:
    def __init__(self) -> None:
        self._notify: Callable[[str, JsonObject], None] | None = None
        self._closed: Callable[[str], None] | None = None
        self.pid = 1234

    def on_notification(self, callback: Callable[[str, JsonObject], None]) -> None:
        self._notify = callback

    def on_closed(self, callback: Callable[[str], None]) -> None:
        self._closed = callback

    def emit(self, method: str, params: JsonObject) -> None:
        assert self._notify is not None
        self._notify(method, params)

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def notify(self, _method: str, _params: JsonObject | None = None) -> None:
        return None

    async def request(
        self, _method: str, _params: JsonObject | None = None, *, timeout: float | None = None
    ) -> JsonObject:
        del timeout
        return {}


def _make_driver(tmp_path: Path) -> tuple[CodexDriver, _FakeTransport, CodexReading]:
    transport = _FakeTransport()
    session = DesktopSession(
        "thread-1",
        cast(DaemonAppServer, transport),
        asyncio.Event(),
    )
    reading = CodexReading("thread-1")
    return CodexDriver(session, reading), transport, reading


def _statuses(reading: CodexReading) -> list[BridgeStatus]:
    return [event for event in reading.unsent if isinstance(event, BridgeStatus)]


def test_codex_driver_emits_explicit_working_and_surviving_unified_exec(tmp_path: Path) -> None:
    driver, transport, reading = _make_driver(tmp_path)

    # Turn starts with an in-progress unified_exec command: working=True, background_items=[].
    transport.emit(
        "turn/started",
        {"threadId": "thread-1", "turn": {"id": "turn-1", "status": "inProgress", "items": []}},
    )
    transport.emit(
        "item/started",
        {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "item": {
                "type": "commandExecution",
                "id": "cmd-bg",
                "source": "unifiedExecStartup",
                "status": "inProgress",
                "command": "sleep 60",
            },
        },
    )
    driver.drain()
    driver.publish_status()
    assert [(s.status, s.working, s.background_items) for s in _statuses(reading)] == [
        ("running", True, []),
    ]

    # Turn completes cleanly while cmd-bg is still running -> idle, working=False, bg item emitted.
    transport.emit(
        "turn/completed",
        {"threadId": "thread-1", "turn": {"id": "turn-1", "status": "completed", "items": []}},
    )
    driver.drain()
    driver.publish_status()
    latest = _statuses(reading)[-1]
    assert latest.status == "idle"
    assert latest.working is False
    assert latest.background_items is not None
    assert len(latest.background_items) == 1
    assert latest.background_items[0].kind == "command"
    assert latest.background_items[0].item_id == "cmd-bg"
    assert latest.background_items[0].working is False

    # Command finishes afterward -> cleared promptly from background_items.
    transport.emit(
        "item/completed",
        {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "item": {
                "type": "commandExecution",
                "id": "cmd-bg",
                "status": "completed",
                "exitCode": 0,
                "aggregatedOutput": "done",
            },
        },
    )
    driver.drain()
    driver.publish_status()
    cleared = _statuses(reading)[-1]
    assert cleared.status == "idle"
    assert cleared.working is False
    assert cleared.background_items == []


def test_codex_driver_drops_interrupted_commands_and_clears_on_unavailable(tmp_path: Path) -> None:
    driver, transport, reading = _make_driver(tmp_path)
    transport.emit(
        "turn/started",
        {"threadId": "thread-1", "turn": {"id": "turn-2", "status": "inProgress", "items": []}},
    )
    transport.emit(
        "item/started",
        {
            "threadId": "thread-1",
            "turnId": "turn-2",
            "item": {
                "type": "commandExecution",
                "id": "cmd-fg",
                "source": "agent",
                "status": "inProgress",
                "command": "pytest",
            },
        },
    )
    transport.emit(
        "turn/completed",
        {"threadId": "thread-1", "turn": {"id": "turn-2", "status": "interrupted", "items": []}},
    )
    driver.drain()
    driver.publish_status()
    idle = _statuses(reading)[-1]
    assert idle.status == "idle"
    assert idle.working is False
    assert idle.background_items == []

    # Unavailable emits working=None and clears any surviving commands.
    transport.emit(
        "turn/started",
        {"threadId": "thread-1", "turn": {"id": "turn-3", "status": "inProgress", "items": []}},
    )
    transport.emit(
        "item/started",
        {
            "threadId": "thread-1",
            "turnId": "turn-3",
            "item": {
                "type": "commandExecution",
                "id": "cmd-survive",
                "source": "unifiedExecStartup",
                "status": "inProgress",
                "command": "tail -f log",
            },
        },
    )
    transport.emit(
        "turn/completed",
        {"threadId": "thread-1", "turn": {"id": "turn-3", "status": "completed", "items": []}},
    )
    driver.drain()
    driver.publish_status()
    assert len(_statuses(reading)[-1].background_items or ()) == 1

    driver.status = "unavailable"
    driver.publish_status()
    unavail = _statuses(reading)[-1]
    assert unavail.status == "unavailable"
    assert unavail.working is None
    assert unavail.background_items == []


def test_codex_driver_tracks_model_effort_and_reroute(tmp_path: Path) -> None:
    driver, transport, reading = _make_driver(tmp_path)
    driver.clock = lambda: 1_700_000_000.0
    driver.status = "running"

    transport.emit(
        "thread/settings/updated",
        {
            "threadId": "thread-1",
            "threadSettings": {"model": "gpt-5.6-luna", "effort": "high"},
        },
    )
    driver.drain()
    driver.publish_status()
    assert (_statuses(reading)[-1].model, _statuses(reading)[-1].reasoning_effort) == (
        "gpt-5.6-luna",
        "high",
    )

    transport.emit(
        "model/rerouted",
        {
            "threadId": "thread-1",
            "turnId": "turn-live",
            "fromModel": "gpt-5.6-luna",
            "toModel": "gpt-5.6-nova",
            "reason": "capacity",
        },
    )
    driver.drain()
    driver.publish_status()
    assert (_statuses(reading)[-1].model, _statuses(reading)[-1].reasoning_effort) == (
        "gpt-5.6-nova",
        "high",
    )

    transport.emit(
        "thread/settings/updated",
        {
            "threadId": "thread-1",
            "threadSettings": {"model": "gpt-5.6-nova", "effort": None},
        },
    )
    driver.drain()
    driver.publish_status()
    assert (_statuses(reading)[-1].model, _statuses(reading)[-1].reasoning_effort) == (
        "gpt-5.6-nova",
        None,
    )

    transport.emit(
        "thread/settings/updated",
        {
            "threadId": "thread-1",
            "threadSettings": {"model": "gpt-5.6-nova", "effort": "bogus-effort"},
        },
    )
    driver.drain()
    driver.publish_status()
    assert (driver.model, driver.reasoning_effort) == ("gpt-5.6-nova", None)


def test_codex_driver_takes_the_model_from_the_rollout_until_the_server_names_one(
    tmp_path: Path,
) -> None:
    def applied(model: str, effort: str) -> str:
        settings = {"model": model, "reasoning_effort": effort}
        payload = {"type": "thread_settings_applied", "thread_settings": settings}
        return json.dumps({"type": "event_msg", "payload": payload}) + "\n"

    rollout = tmp_path / "rollout-thread-1.jsonl"
    _ = rollout.write_text(applied("gpt-5.6-nova", "high") + applied("gpt-5.6-luna", "low"))
    driver, _transport, reading = _make_driver(tmp_path)
    driver.session.rollout_path = str(rollout)
    driver.status = "idle"
    driver.publish_status()
    assert (_statuses(reading)[-1].model, _statuses(reading)[-1].reasoning_effort) == (
        "gpt-5.6-luna",
        "low",
    )

    driver.model = "gpt-5.6-sol"
    driver.publish_status()
    assert _statuses(reading)[-1].model == "gpt-5.6-sol"


def test_codex_driver_lists_nested_sub_agents_and_their_commands_under_their_starters(
    tmp_path: Path,
) -> None:
    driver, transport, reading = _make_driver(tmp_path)
    driver.status = "idle"

    def item(method: str, thread: str, body: dict[str, object]) -> None:
        transport.emit(method, {"threadId": thread, "turnId": f"{thread}-turn", "item": body})

    def spawned(starter: str, child: str) -> None:
        body: dict[str, object] = {
            "type": "subAgentActivity",
            "id": f"call-{child}",
            "kind": "started",
            "agentThreadId": child,
            "agentPath": f"/root/{child}",
        }
        item("item/started", starter, body)

    spawned("thread-1", "outer")
    spawned("outer", "inner")
    command: dict[str, object] = {
        "type": "commandExecution",
        "id": "exec-1",
        "command": "sleep 40",
        "source": "unifiedExecStartup",
        "status": "inProgress",
    }
    item("item/started", "inner", command)
    for thread in ("inner", "outer"):
        turn: dict[str, object] = {"id": f"{thread}-turn", "status": "completed", "items": []}
        transport.emit("turn/completed", {"threadId": thread, "turn": turn})
    driver.drain()
    driver.publish_status()

    # Both sub-agents ended; they stay, idle, above the command that still runs.
    listed = _statuses(reading)[-1].background_items or []
    assert {(one.item_id, one.parent_id, one.working) for one in listed} == {
        ("outer", None, False),
        ("inner", "outer", False),
        ("exec-1", "inner", False),
    }

    item("item/completed", "inner", command | {"status": "completed"})
    driver.drain()
    driver.publish_status()
    assert _statuses(reading)[-1].background_items == []


def test_codex_driver_tracks_subagent_threads_and_clears_on_activity_or_unavailable(
    tmp_path: Path,
) -> None:
    driver, transport, reading = _make_driver(tmp_path)
    driver.clock = lambda: 1_700_000_100.0
    driver.status = "idle"

    # Unrelated foreign thread never enters background_items.
    transport.emit(
        "thread/status/changed",
        {"threadId": "stranger-thread", "status": {"type": "active"}},
    )
    transport.emit(
        "item/completed",
        {
            "threadId": "thread-1",
            "turnId": "t1",
            "item": {
                "type": "collabAgentToolCall",
                "id": "call-spawn",
                "tool": "spawnAgent",
                "status": "completed",
                "senderThreadId": "thread-1",
                "receiverThreadIds": ["child-1"],
                "prompt": "Audit module",
                "agentsStates": {"child-1": {"status": "running"}},
            },
        },
    )
    driver.drain()
    driver.publish_status()
    bg = _statuses(reading)[-1].background_items or []
    assert [(item.kind, item.item_id, item.working) for item in bg] == [("agent", "child-1", True)]

    # Child completion via subAgentActivity clears it immediately.
    transport.emit(
        "item/completed",
        {
            "threadId": "thread-1",
            "turnId": "t1",
            "item": {
                "type": "subAgentActivity",
                "id": "act-1",
                "agentPath": "/child-1",
                "agentThreadId": "child-1",
                "kind": "completed",
            },
        },
    )
    driver.drain()
    driver.publish_status()
    assert _statuses(reading)[-1].background_items == []

    # Child lifecycle turn/started reopens it; unavailable clears it.
    transport.emit(
        "turn/started",
        {"threadId": "child-1", "turn": {"id": "ct-2", "status": "inProgress", "items": []}},
    )
    driver.drain()
    driver.publish_status()
    assert len(_statuses(reading)[-1].background_items or []) == 1

    driver.status = "unavailable"
    driver.publish_status()
    assert _statuses(reading)[-1].background_items == []


def test_codex_rollout_settings_streams_oversized_rows_and_preserves_offset_semantics(
    tmp_path: Path,
) -> None:
    def applied(model: str, effort: str) -> str:
        settings = {"model": model, "reasoning_effort": effort}
        payload = {"type": "thread_settings_applied", "thread_settings": settings}
        return json.dumps({"type": "event_msg", "payload": payload})

    rollout = tmp_path / "rollout.jsonl"
    first = applied("gpt-5.6-nova", "high") + "\n"
    filler = (
        json.dumps({"type": "response_item", "payload": {"text": "a" * (5 * 1024 * 1024)}}) + "\n"
    )
    updated = applied("gpt-5.6-luna", "low") + "\n"
    pending_line = applied("gpt-5.6-sol", "medium")
    complete_prefix = first + filler + filler + filler + "{bad-json\n" + updated
    _ = rollout.write_text(complete_prefix + pending_line, encoding="utf-8")

    tracker = CodexRolloutSettings(rollout)
    tracemalloc.start()
    try:
        tracker.refresh()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert (tracker.model, tracker.effort) == ("gpt-5.6-luna", "low")
    assert tracker._offset == len(complete_prefix.encode())
    # Streaming 3x 5 MiB rows must stay far below whole-block widening (~45 MiB).
    assert peak < 24 * 1024 * 1024

    # Completing the trailing partial line advances cleanly.
    with rollout.open("a", encoding="utf-8") as fh:
        _ = fh.write("\n")
    tracker.refresh()
    assert (tracker.model, tracker.effort) == ("gpt-5.6-sol", "medium")

    # Truncation/replacement resets state and reads from byte 0.
    fresh = applied("gpt-5.6-terra", "low") + "\n"
    _ = rollout.write_text(fresh, encoding="utf-8")
    tracker.refresh()
    assert (tracker.model, tracker.effort) == ("gpt-5.6-terra", "low")
    assert tracker._offset == len(fresh.encode())

    # An oversized row stops without discarding earlier settings or rewinding past them.
    with rollout.open("a", encoding="utf-8") as fh:
        _ = fh.write(
            json.dumps({"type": "response_item", "payload": {"text": "x" * MAX_BLOCK_BYTES}}) + "\n"
        )
    tracker.refresh()
    assert (tracker.model, tracker.effort) == ("gpt-5.6-terra", "low")
    assert tracker._offset == len(fresh.encode())

    # A row with an effort that Meiva does not know is read like any other, and names no effort.
    bad_rollout = tmp_path / "bad-effort.jsonl"
    good = applied("gpt-5.6-nova", "high") + "\n"
    bad = applied("gpt-5.6-nova", "unknown-effort") + "\n"
    _ = bad_rollout.write_text(good + bad, encoding="utf-8")
    bad_tracker = CodexRolloutSettings(bad_rollout)
    bad_tracker.refresh()
    assert (bad_tracker.model, bad_tracker.effort) == ("gpt-5.6-nova", None)
    assert bad_tracker._offset == len((good + bad).encode())
