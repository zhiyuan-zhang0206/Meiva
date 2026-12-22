"""What a Claude Code session reports as working, and which background work it reports as alive."""

import asyncio
import json
import os
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from base.api_contracts.external_bridge.wire import (
    BRIDGE_EVENTS,
    BRIDGE_PULL,
    BridgeBinding,
    BridgeEvents,
    BridgeStatus,
)
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.claude.record import ClaudeRecord
from meiva_meta_harness.external_bridge.core.claude.runner import ClaudeResumeOptions
from meiva_meta_harness.external_bridge.core.claude.sender import ClaudeSender

_SESSION_ID = "00000000-0000-4000-b000-00000000f020"


def _row(kind: str, second: int, **fields: object) -> dict[str, object]:
    stamp = f"2026-12-21T19:00:{second:02d}Z"
    return {"type": kind, "uuid": f"r{second}", "timestamp": stamp, **fields}


def _assistant(second: int, stop: str, content: list[dict[str, object]]) -> dict[str, object]:
    message = {"id": f"m{second}", "role": "assistant", "stop_reason": stop, "content": content}
    return _row("assistant", second, message=message)


def _call(second: int, call: str, name: str) -> dict[str, object]:
    block: dict[str, object] = {"type": "tool_use", "id": call, "name": name, "input": {}}
    return _assistant(second, "tool_use", [block])


def _result(second: int, call: str, **result: object) -> dict[str, object]:
    block = {"type": "tool_result", "tool_use_id": call, "content": ""}
    message = {"role": "user", "content": [block]}
    return _row("user", second, message=message, toolUseResult=result)


def _end(second: int) -> dict[str, object]:
    return _assistant(second, "end_turn", [{"type": "text", "text": "Done for now"}])


def _notices(*tasks: str) -> str:
    return "\n".join(
        f"<task-notification><task-id>{task}</task-id><status>completed</status>"
        "</task-notification>"
        for task in tasks
    )


def _launched(*agents: str) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index, agent in enumerate(agents):
        rows.append(_call(index * 2 + 1, f"call-{agent}", "Agent"))
        rows.append(
            _result(index * 2 + 2, f"call-{agent}", agentId=agent, isAsync=True, status="launched")
        )
    return rows


def _append(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        _ = stream.write("".join(json.dumps(row) + "\n" for row in rows))


def _read(reader: ClaudeRecord) -> None:
    while True:
        _ = reader.read()
        if reader.at_end:
            return


def _agents(reader: ClaudeRecord, *, agents_since: float | None = None) -> set[str | None]:
    items = reader.background_items(
        session_active=True, running_commands=frozenset(), agents_since=agents_since
    )
    return {item.item_id for item in items}


@pytest.mark.parametrize(
    "notice",
    [
        pytest.param(
            _row(
                "user",
                30,
                origin={"kind": "task-notification"},
                message={"role": "user", "content": _notices("one", "two")},
            ),
            id="idle-session",
        ),
        pytest.param(
            _row(
                "attachment",
                30,
                attachment={
                    "type": "queued_command",
                    "commandMode": "task-notification",
                    "prompt": _notices("one", "two"),
                    "origin": {"kind": "task-notification"},
                },
            ),
            id="running-turn",
        ),
        pytest.param(
            _row("queue-operation", 30, operation="enqueue", content=_notices("one", "two")),
            id="queued",
        ),
    ],
)
def test_every_form_of_completion_notice_ends_each_sub_agent_it_names(
    tmp_path: Path, notice: dict[str, object]
) -> None:
    path = tmp_path / "record.jsonl"
    _append(path, _launched("one", "two", "three"))
    reader = ClaudeRecord(path, session_id=_SESSION_ID)
    _read(reader)
    assert _agents(reader) == {"one", "two", "three"}

    _append(path, [notice])
    _read(reader)

    assert _agents(reader) == {"three"}


def test_a_message_restarts_a_finished_sub_agent_and_an_old_process_takes_its_own_along(
    tmp_path: Path,
) -> None:
    path = tmp_path / "record.jsonl"
    finished = _row("queue-operation", 10, operation="enqueue", content=_notices("one"))
    _append(path, [*_launched("one"), finished])
    reader = ClaudeRecord(path, session_id=_SESSION_ID)
    _read(reader)
    assert _agents(reader) == set()

    _append(path, [_call(20, "send", "SendMessage"), _result(21, "send", resumedAgentId="one")])
    _read(reader)

    assert _agents(reader) == {"one"}
    # A process that started after the sub-agent cannot be the one that holds it.
    assert _agents(reader, agents_since=4_000_000_000.0) == set()


def test_the_turn_is_open_until_the_main_loop_stops(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    reader = ClaudeRecord(path, session_id=_SESSION_ID)

    def after(*rows: dict[str, object]) -> bool:
        _append(path, list(rows))
        _read(reader)
        return reader.turn_open

    prompt = _row("user", 1, message={"role": "user", "content": "Do it"})
    assert after(prompt)
    # A foreground tool may run for minutes without a row.
    assert after(_call(2, "slow", "Bash"))
    assert after(_result(3, "slow"))
    assert not after(_end(4))
    assert not after(_row("queue-operation", 5, operation="enqueue", content=_notices("x")))
    assert after(_row("user", 6, message={"role": "user", "content": "And this"}))
    interrupted = {"role": "user", "content": "[Request interrupted by user]"}
    assert not after(_row("user", 7, message=interrupted))
    command = {"role": "user", "content": "<command-name>/model</command-name>"}
    output = {"role": "user", "content": "<local-command-stdout>ok</local-command-stdout>"}
    assert not after(_row("user", 8, message=command), _row("user", 9, message=output))


@contextmanager
def _background_command(output: Path) -> Generator[subprocess.Popen[bytes]]:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as stream:
        command = subprocess.Popen(["/bin/sleep", "60"], stdout=stream)
    try:
        yield command
    finally:
        command.kill()
        _ = command.wait()


async def test_a_busy_session_with_a_stopped_main_loop_reports_its_live_background_only(
    tmp_path: Path,
) -> None:
    claude_home = tmp_path / ".claude"
    transcript = claude_home / "projects" / "demo" / f"{_SESSION_ID}.jsonl"
    _append(
        transcript,
        [
            *_launched("one"),
            _call(10, "shell", "Bash"),
            _result(11, "shell", backgroundTaskId="bg-live"),
            _call(12, "gone", "Bash"),
            # No notice ever comes for this one, and no process holds its output.
            _result(13, "gone", backgroundTaskId="bg-gone"),
            _end(14),
        ],
    )
    sessions = claude_home / "sessions"
    sessions.mkdir(parents=True)
    # This process stands for Claude Code: its child is the background command.
    owner = {"pid": os.getpid(), "sessionId": _SESSION_ID, "status": "busy"}
    _ = (sessions / "owner.json").write_text(json.dumps(owner))
    statuses: list[BridgeStatus] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == BRIDGE_PULL:
            return httpx.Response(200, json={"items": [], "next_cursor": None})
        assert request.url.path == BRIDGE_EVENTS
        events = BridgeEvents.model_validate_json(request.content).events
        statuses.extend(event for event in events if isinstance(event, BridgeStatus))
        return httpx.Response(204)

    binding = BridgeBinding(
        agent_uuid=UUID("0190a000-0000-7000-8000-000000000003"),
        binding_id="c" * 32,
        provider="claude_code",
        native_session_id=_SESSION_ID,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        sender = ClaudeSender(
            BridgeClient(
                BridgeHost("https://bridge.example.test/bridge/v1", lambda: "tok", http),
                binding,
                Path("/fixture-home"),
            ),
            tmp_path / "uploads",
            claude_home,
            _SESSION_ID,
            lambda: ClaudeResumeOptions(
                cli_path=tmp_path / "claude", session_id=_SESSION_ID, environ={}
            ),
            os.getpid(),
        )

        async def cycle() -> tuple[str, bool | None, set[str | None]]:
            async with asyncio.TaskGroup() as tasks:
                await sender.cycle(asyncio.Event(), tasks=tasks)
            last = statuses[-1]
            items = last.background_items or []
            return last.status, last.working, {item.item_id for item in items}

        with _background_command(tmp_path / "tasks" / "bg-live.output") as command:
            assert await cycle() == ("idle", False, {"bg-live", "one"})
            command.kill()
            _ = command.wait()
            assert await cycle() == ("idle", False, {"one"})
        finished = _row("queue-operation", 20, operation="enqueue", content=_notices("one"))
        _append(transcript, [finished])
        assert await cycle() == ("idle", False, set())
        _append(transcript, [_call(30, "fg", "Agent")])
        # A foreground sub-agent call is a foreground tool call.
        assert await cycle() == ("running", True, set())
