from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest

from base.api_contracts.external_bridge.wire import BridgeBinding, BridgeStatus, BridgeUsage
from base.lm.harness.codex.daemon_transport import DaemonAppServer
from base.lm.harness.codex.desktop import DesktopSession
from base.lm.harness.codex.frames import JsonObject
from meiva_meta_harness.external_bridge.core.codex_driver import CodexDriver
from meiva_meta_harness.external_bridge.core.codex_state import CodexState, open_codex_state

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000002"),
    binding_id="b" * 32,
    generation=1,
    provider="codex",
    native_session_id="thread-1",
)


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


def _make_driver(tmp_path: Path) -> tuple[CodexDriver, _FakeTransport, CodexState]:
    transport = _FakeTransport()
    session = DesktopSession(
        "thread-1",
        cast(DaemonAppServer, transport),
        asyncio.Event(),
    )
    state = open_codex_state(tmp_path / "codex.db", _BINDING, darwin=False)
    return CodexDriver(session, state), transport, state


def _statuses(state: CodexState) -> list[BridgeStatus]:
    return [
        event.payload
        for event in state.pending(limit=100)
        if isinstance(event.payload, BridgeStatus)
    ]


def test_codex_driver_emits_explicit_working_and_surviving_unified_exec(tmp_path: Path) -> None:
    driver, transport, state = _make_driver(tmp_path)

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
    assert [(s.status, s.working, s.background_items) for s in _statuses(state)] == [
        ("running", True, []),
    ]

    # Turn completes cleanly while cmd-bg is still running -> idle, working=False, bg item emitted.
    transport.emit(
        "turn/completed",
        {"threadId": "thread-1", "turn": {"id": "turn-1", "status": "completed", "items": []}},
    )
    driver.drain()
    driver.publish_status()
    latest = _statuses(state)[-1]
    assert latest.status == "idle"
    assert latest.working is False
    assert latest.background_items is not None
    assert len(latest.background_items) == 1
    assert latest.background_items[0].kind == "command"
    assert latest.background_items[0].item_id == "cmd-bg"
    assert latest.background_items[0].has_live_background is True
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
    cleared = _statuses(state)[-1]
    assert cleared.status == "idle"
    assert cleared.working is False
    assert cleared.background_items == []


def test_codex_driver_drops_interrupted_commands_and_clears_on_unavailable(tmp_path: Path) -> None:
    driver, transport, state = _make_driver(tmp_path)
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
    idle = _statuses(state)[-1]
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
    assert len(_statuses(state)[-1].background_items or ()) == 1

    driver.status = "unavailable"
    driver.publish_status()
    unavail = _statuses(state)[-1]
    assert unavail.status == "unavailable"
    assert unavail.working is None
    assert unavail.background_items == []


def _usages(state: CodexState) -> list[BridgeUsage]:
    return [
        event.payload
        for event in state.pending(limit=100)
        if isinstance(event.payload, BridgeUsage)
    ]


def _seed_v1_codex_db(db_path: Path, thread_id: str, *, seq: int) -> None:
    conn = sqlite3.connect(db_path)
    try:
        _ = conn.execute(
            "CREATE TABLE checkpoint (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
            "offset INTEGER NOT NULL, file_id TEXT NOT NULL, anchor TEXT NOT NULL, "
            "seq INTEGER NOT NULL, status TEXT NOT NULL) STRICT"
        )
        _ = conn.execute(
            "CREATE TABLE event_outbox (seq INTEGER PRIMARY KEY, event_json TEXT NOT NULL) STRICT"
        )
        _ = conn.execute(
            "CREATE TABLE attempts (operation_id TEXT PRIMARY KEY, native_key TEXT NOT NULL UNIQUE, "
            "admitted INTEGER NOT NULL CHECK (admitted IN (0, 1)), "
            "acked INTEGER NOT NULL DEFAULT 0 CHECK (acked IN (0, 1)), "
            "in_context INTEGER NOT NULL DEFAULT 0 CHECK (in_context IN (0, 1))) STRICT"
        )
        _ = conn.execute(
            "CREATE TABLE codex_inputs (operation_id TEXT PRIMARY KEY, "
            "native_key TEXT NOT NULL UNIQUE, expected_turn TEXT, admitted_turn TEXT, "
            "context_item TEXT, rejected INTEGER NOT NULL DEFAULT 0 CHECK (rejected IN (0, 1))) STRICT"
        )
        _ = conn.execute(
            "CREATE TABLE codex_turns (turn_id TEXT PRIMARY KEY, projection TEXT NOT NULL) STRICT"
        )
        _ = conn.execute("INSERT INTO checkpoint VALUES (1, 0, ?, '', ?, 'idle')", (thread_id, seq))
        _ = conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()


def test_codex_driver_tracks_model_effort_reroute_and_live_usage_fallback(tmp_path: Path) -> None:
    driver, transport, state = _make_driver(tmp_path)
    driver.clock = lambda: 1_700_000_000.0
    driver.status = "running"

    transport.emit(
        "thread/settings/updated",
        {
            "threadId": "thread-1",
            "threadSettings": {"model": "gpt-5.6-luna", "effort": "high"},
        },
    )
    transport.emit(
        "thread/tokenUsage/updated",
        {
            "threadId": "thread-1",
            "turnId": "turn-live",
            "tokenUsage": {
                "last": {
                    "inputTokens": 500,
                    "cachedInputTokens": 200,
                    "outputTokens": 40,
                    "reasoningOutputTokens": 10,
                },
                "total": {
                    "inputTokens": 500,
                    "cachedInputTokens": 200,
                    "outputTokens": 40,
                    "reasoningOutputTokens": 10,
                },
            },
        },
    )
    driver.drain()
    driver.publish_status()
    assert (_statuses(state)[-1].model, _statuses(state)[-1].reasoning_effort) == (
        "gpt-5.6-luna",
        "high",
    )
    usages = _usages(state)
    assert [
        (u.call_id, u.model, u.input_tokens, u.cache_read_tokens, u.output_tokens) for u in usages
    ] == [("codex:thread-1:turn-live:step:1", "gpt-5.6-luna", 500, 200, 40)]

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
    assert (_statuses(state)[-1].model, _statuses(state)[-1].reasoning_effort) == (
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
    assert (_statuses(state)[-1].model, _statuses(state)[-1].reasoning_effort) == (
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
    with pytest.raises(ValueError, match="Unknown Codex reasoning effort"):
        driver.drain()


def test_codex_driver_backfills_rollout_usage_v1_to_v2_without_double_counting(
    tmp_path: Path,
) -> None:
    rollout = tmp_path / "rollout-thread-1.jsonl"
    rows = [
        {
            "timestamp": "2026-12-21T10:00:00Z",
            "ordinal": 1,
            "type": "event_msg",
            "payload": {
                "type": "thread_settings_applied",
                "thread_settings": {"model": "gpt-5.6-luna", "reasoning_effort": "low"},
            },
        },
        {
            "timestamp": "2026-12-21T10:00:05Z",
            "ordinal": 2,
            "type": "token_usage_record",
            "payload": {
                "thread_id": "thread-1",
                "turn_id": "turn-hist",
                "response_id": "resp-hist-1",
                "usage": {
                    "input_tokens": 1000,
                    "cached_input_tokens": 600,
                    "cache_write_input_tokens": 0,
                    "output_tokens": 90,
                    "reasoning_output_tokens": 15,
                },
            },
        },
        {
            "timestamp": "2026-12-21T10:00:06Z",
            "ordinal": 3,
            "type": "token_usage_record",
            "payload": {
                "thread_id": "thread-1",
                "turn_id": "turn-live-already",
                "response_id": "resp-live-dup",
                "usage": {
                    "input_tokens": 200,
                    "cached_input_tokens": 0,
                    "output_tokens": 20,
                    "reasoning_output_tokens": 0,
                },
            },
        },
    ]
    _ = rollout.write_text("\n".join(json.dumps(row) for row in rows) + "\n")

    db_path = tmp_path / "legacy-codex.db"
    _seed_v1_codex_db(db_path, "thread-1", seq=5)
    state = open_codex_state(db_path, _BINDING, darwin=False)
    assert state.checkpoint().usage_offset == 0

    transport = _FakeTransport()
    session = DesktopSession("thread-1", cast(DaemonAppServer, transport), asyncio.Event())
    session.rollout_path = str(rollout)
    driver = CodexDriver(session, state, clock=lambda: 1_700_000_010.0)
    driver.status = "idle"

    # Simulate a turn that already emitted live fallback usage before rollout appeared.
    with state.edit() as edit:
        view = edit.turn("turn-live-already")
        view.usage_steps = 1
        edit.put_turn("turn-live-already", view)

    # Live notification arriving while rollout is readable must be skipped.
    transport.emit(
        "thread/tokenUsage/updated",
        {
            "threadId": "thread-1",
            "turnId": "turn-hist",
            "tokenUsage": {
                "last": {"inputTokens": 999, "outputTokens": 99},
                "total": {"inputTokens": 999, "outputTokens": 99},
            },
        },
    )
    driver.drain()
    driver.publish_status()

    usages = _usages(state)
    assert [u.call_id for u in usages] == ["codex:thread-1:resp-hist-1"]
    assert (usages[0].model, usages[0].input_tokens, usages[0].cache_read_tokens) == (
        "gpt-5.6-luna",
        1000,
        600,
    )
    assert state.checkpoint().usage_offset == rollout.stat().st_size
    assert (_statuses(state)[-1].model, _statuses(state)[-1].reasoning_effort) == (
        "gpt-5.6-luna",
        "low",
    )


def test_codex_driver_tracks_subagent_threads_and_clears_on_activity_or_unavailable(
    tmp_path: Path,
) -> None:
    driver, transport, state = _make_driver(tmp_path)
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
    bg = _statuses(state)[-1].background_items or []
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
    assert _statuses(state)[-1].background_items == []

    # Child lifecycle turn/started reopens it; unavailable clears it.
    transport.emit(
        "turn/started",
        {"threadId": "child-1", "turn": {"id": "ct-2", "status": "inProgress", "items": []}},
    )
    driver.drain()
    driver.publish_status()
    assert len(_statuses(state)[-1].background_items or []) == 1

    driver.status = "unavailable"
    driver.publish_status()
    assert _statuses(state)[-1].background_items == []
