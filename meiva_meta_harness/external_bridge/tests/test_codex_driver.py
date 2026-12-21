from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import cast
from uuid import UUID

from base.api_contracts.external_bridge.wire import BridgeBinding, BridgeStatus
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
