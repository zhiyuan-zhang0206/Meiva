"""What a Claude Code session reports as working, and which background work it reports as alive."""

import asyncio
import json
import os
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from base.api_contracts.external_bridge.wire import (
    BRIDGE_EVENTS,
    BRIDGE_PULL,
    BridgeBackgroundItem,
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


def _subagent(
    record: Path, agent: str, rows: list[dict[str, object]] | None = None, **meta: object
) -> None:
    """Write what Claude Code keeps for one sub-agent: its meta file and its own record."""
    directory = record.parent / _SESSION_ID / "subagents"
    directory.mkdir(parents=True, exist_ok=True)
    _ = (directory / f"agent-{agent}.meta.json").write_text(
        json.dumps({"description": agent, "toolUseId": f"call-{agent}"} | meta)
    )
    _append(directory / f"agent-{agent}.jsonl", rows or [])


def _append(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        _ = stream.write("".join(json.dumps(row) + "\n" for row in rows))


def _read(reader: ClaudeRecord) -> None:
    while True:
        _ = reader.read()
        if reader.at_end:
            reader.subagents.refresh()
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
    for agent in ("one", "two", "three"):
        _subagent(path, agent)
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
    _subagent(path, "one", [_call(5, "work", "Bash")])
    reader = ClaudeRecord(path, session_id=_SESSION_ID)
    _read(reader)
    assert _agents(reader) == set()

    # A message sent to it starts another run, which its own record shows.
    _subagent(path, "one", [_row("user", 21, message={"role": "user", "content": "Go on"})])
    _read(reader)

    assert _agents(reader) == {"one"}
    # A process that started after the sub-agent cannot be the one that holds it.
    assert _agents(reader, agents_since=4_000_000_000.0) == set()


def test_a_sub_agent_ends_by_its_parents_notice_or_by_its_own_final_answer(
    tmp_path: Path,
) -> None:
    path = tmp_path / "record.jsonl"
    _append(path, _launched("outer"))
    working = [_call(5, "work", "Bash")]
    _subagent(path, "outer", working)
    # Neither inner one has a `finished` meta.
    _subagent(path, "told", working, parentAgentId="outer")
    _subagent(path, "answered", working, parentAgentId="outer")
    reader = ClaudeRecord(path, session_id=_SESSION_ID)
    _read(reader)
    assert _agents(reader) == {"outer", "told", "answered"}

    # The end of a nested sub-agent is written in its parent's record.
    notice = _row("queue-operation", 30, operation="enqueue", content=_notices("told"))
    _subagent(path, "outer", [notice])
    _subagent(path, "answered", [_end(31)], parentAgentId="outer")
    _read(reader)

    assert _agents(reader) == {"outer"}


def test_no_sub_agent_is_listed_until_every_record_was_read_once(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    _append(path, _launched("outer"))
    _subagent(path, "outer", [_call(5, "work", "Bash")])
    _subagent(path, "told", [_call(5, "work", "Bash")], parentAgentId="outer")
    # The end of `outer` stands in a record that is read after its own.
    notice = _row("queue-operation", 30, operation="enqueue", content=_notices("outer", "told"))
    _subagent(path, "z-last", [notice, _end(31)])
    reader = ClaudeRecord(path, session_id=_SESSION_ID)
    while not reader.read() and not reader.at_end:
        pass
    reader.subagents.step_bytes = 1

    reader.subagents.refresh()
    assert not reader.subagents.caught_up
    assert _agents(reader) == set()

    while not reader.subagents.caught_up:
        reader.subagents.refresh()
    assert _agents(reader) == set()


def test_work_a_sub_agent_started_is_listed_under_it(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    _append(path, _launched("outer"))
    # A sub-agent's record says what a call started in the result's text only.
    block: dict[str, object] = {
        "type": "tool_result",
        "tool_use_id": "shell",
        "content": "Command running in background with ID: bg-inner. Output is being written.",
    }
    _subagent(
        path,
        "outer",
        [
            _call(5, "shell", "Bash"),
            _row("user", 6, message={"role": "user", "content": [block]}),
            _call(7, "call-inner", "Agent"),
        ],
    )
    _subagent(path, "inner", parentAgentId="outer", requestShape="foreground")
    reader = ClaudeRecord(path, session_id=_SESSION_ID)
    _read(reader)

    items = reader.background_items(
        session_active=True, running_commands=frozenset({"bg-inner"}), agents_since=None
    )

    assert {(item.item_id, item.parent_id, item.working) for item in items} == {
        ("outer", None, True),
        ("inner", "outer", True),
        ("bg-inner", "outer", False),
    }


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
    # A notice the CLI only writes down opens no turn, nor does the reminder written with it.
    reminder = _row(
        "user", 5, isMeta=True, message={"role": "user", "content": "<system-reminder>"}
    )
    written = _row(
        "user",
        5,
        origin={"kind": "task-notification"},
        queueTranscriptOnly=True,
        message={"role": "user", "content": _notices("y")},
    )
    assert not after(reminder | {"uuid": "reminder"}, written | {"uuid": "written"})
    assert after(_row("user", 6, message={"role": "user", "content": "And this"}))
    interrupted = {"role": "user", "content": "[Request interrupted by user]"}
    assert not after(_row("user", 7, message=interrupted))
    command = {"role": "user", "content": "<command-name>/model</command-name>"}
    output = {"role": "user", "content": "<local-command-stdout>ok</local-command-stdout>"}
    assert not after(_row("user", 8, message=command), _row("user", 9, message=output))


def _epoch(hour: int, minute: int = 0, second: int = 0) -> float:
    return datetime(2026, 12, 21, hour, minute, second, tzinfo=UTC).timestamp()


def _tool(
    second: int,
    call: str,
    name: str,
    tool_input: dict[str, object],
    *,
    content: str = "",
    result: dict[str, object],
) -> list[dict[str, object]]:
    use: dict[str, object] = {"type": "tool_use", "id": call, "name": name, "input": tool_input}
    returned = {"type": "tool_result", "tool_use_id": call, "content": content}
    message = {"role": "user", "content": [returned]}
    return [
        _assistant(second, "tool_use", [use]),
        _row("user", second + 1, message=message, toolUseResult=result),
    ]


def _cron(
    second: int, job: str, cron: str, *, recurring: bool, **result: object
) -> list[dict[str, object]]:
    tool_input: dict[str, object] = {"cron": cron, "prompt": f"check {job}"}
    if not recurring:
        tool_input["recurring"] = False
    content = f"Scheduled recurring job {job}. Auto-expires after 30 days."
    if not recurring:
        content = f"Scheduled one-shot task {job}. It will fire once then auto-delete."
    facts: dict[str, object] = {
        "id": job,
        "humanSchedule": cron,
        "recurring": recurring,
        "durable": False,
    }
    return _tool(
        second, f"call-{job}", "CronCreate", tool_input, content=content, result=facts | result
    )


def _wakeup(second: int, call: str, due: float) -> list[dict[str, object]]:
    return _tool(
        second,
        call,
        "ScheduleWakeup",
        {"delaySeconds": 600, "prompt": f"loop {call}", "reason": "wait"},
        result={"scheduledFor": int(due * 1000), "clampedDelaySeconds": 600, "wasClamped": False},
    )


def _items(
    path: Path, now: float, *, since: float | None = None
) -> dict[str | None, BridgeBackgroundItem]:
    reader = ClaudeRecord(path, session_id=_SESSION_ID, clock=lambda: now, cron_zone=UTC)
    _read(reader)
    items = reader.background_items(
        session_active=True, running_commands=frozenset(), agents_since=since
    )
    return {item.item_id: item for item in items}


def test_a_session_cron_is_reported_until_it_fires_is_deleted_or_expires(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    _append(
        path,
        [
            *_cron(1, "aaaa0001", "7 * * * *", recurring=True),
            *_cron(3, "aaaa0002", "30 20 21 12 *", recurring=False),
            # A newer CLI states the next fire itself.
            *_cron(
                5,
                "aaaa0003",
                "0 23 21 12 *",
                recurring=False,
                nextFireAt=int(_epoch(23) * 1000),
            ),
        ],
    )

    items = _items(path, _epoch(19, 30))
    assert {item.kind for item in items.values()} == {"cron"}
    assert (
        items["aaaa0001"].scheduled_at,
        items["aaaa0001"].until,
        items["aaaa0001"].cron_expr,
        items["aaaa0001"].timezone,
    ) == (_epoch(20, 7), _epoch(19, 0, 2) + 30 * 86400, "7 * * * *", "UTC")
    assert (
        items["aaaa0002"].scheduled_at,
        items["aaaa0002"].cron_expr,
        items["aaaa0002"].timezone,
    ) == (_epoch(20, 30), None, None)
    assert (
        items["aaaa0003"].scheduled_at,
        items["aaaa0003"].cron_expr,
        items["aaaa0003"].timezone,
    ) == (_epoch(23), None, None)

    # A fired one-shot is gone at once; the row is the one that opens its turn.
    fired = _row(
        "user",
        0,
        isMeta=True,
        turnOrigin="scheduled",
        message={"role": "user", "content": "check aaaa0002"},
    ) | {"uuid": "fired", "timestamp": "2026-12-21T20:30:00Z"}
    _append(path, [fired])
    assert set(_items(path, _epoch(20, 30, 1))) == {"aaaa0001", "aaaa0003"}

    _append(
        path,
        _tool(20, "drop", "CronDelete", {"id": "aaaa0003"}, result={"id": "aaaa0003"}),
    )
    assert set(_items(path, _epoch(20, 31))) == {"aaaa0001"}
    assert _items(path, _epoch(19) + 31 * 86400) == {}


def test_a_cron_the_cli_refused_is_not_reported(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    call, refused = _cron(1, "never", "0 0 31 2 *", recurring=False)
    block = {
        "type": "tool_result",
        "tool_use_id": "call-never",
        "is_error": True,
        "content": "Cron expression does not match any calendar date in the next year.",
    }
    _append(path, [call, refused | {"message": {"role": "user", "content": [block]}}])
    reader = ClaudeRecord(path, session_id=_SESSION_ID, cron_zone=UTC)
    _read(reader)
    assert _agents(reader) == set()


def test_a_sub_agent_label_cut_inside_a_character_is_still_reported(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    _append(path, _launched("one"))
    # JavaScript cuts strings by UTF-16 units, and JSON can carry the half that is left.
    _subagent(path, "one", description="Check \ud83d")
    reader = ClaudeRecord(path, session_id=_SESSION_ID)
    _read(reader)
    (item,) = reader.background_items(
        session_active=True, running_commands=frozenset(), agents_since=None
    )
    assert (item.item_id, item.description) == ("one", "Check \ufffd")


def test_a_listed_one_shot_job_is_not_taken_for_a_recurring_one(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    job: dict[str, object] = {
        "id": "bbbb0001",
        "cron": "30 20 21 12 *",
        "humanSchedule": "once",
        "prompt": "check",
        "durable": False,
    }
    _append(path, _tool(1, "list", "CronList", {}, result={"jobs": [job]}))

    item = _items(path, _epoch(19, 30))["bbbb0001"]

    assert item.description.startswith("one-shot")
    assert item.scheduled_at is None


def test_a_wakeup_is_replaced_by_the_next_one_and_ended_by_stop(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    _append(path, [*_wakeup(1, "first", _epoch(19, 20)), *_wakeup(3, "second", _epoch(19, 30))])

    items = _items(path, _epoch(19, 5))

    assert set(items) == {"wakeup:second"}
    assert items["wakeup:second"].kind == "wakeup"
    assert items["wakeup:second"].scheduled_at == _epoch(19, 30)

    stopped: dict[str, object] = {"scheduledFor": 0, "stopped": True, "cancelledWakeups": 1}
    _append(path, _tool(5, "stop", "ScheduleWakeup", {"stop": True}, result=stopped))
    assert _items(path, _epoch(19, 5)) == {}


def test_a_restarted_process_keeps_the_crons_only(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    _append(
        path,
        [
            *_cron(1, "aaaa0001", "7 * * * *", recurring=True),
            *_wakeup(3, "loop", _epoch(19, 30)),
            *_monitor(5, "mon-a", timeout_ms=3_600_000),
        ],
    )
    assert set(_items(path, _epoch(19, 5))) == {"aaaa0001", "wakeup:loop", "mon-a"}

    assert set(_items(path, _epoch(19, 5), since=_epoch(19, 1))) == {"aaaa0001"}


def _monitor(
    second: int, task: str, *, timeout_ms: int, persistent: bool = False
) -> list[dict[str, object]]:
    return _tool(
        second,
        f"call-{task}",
        "Monitor",
        {"command": "tail -f log", "description": f"watch {task}", "timeout_ms": timeout_ms},
        result={"taskId": task, "timeoutMs": timeout_ms, "persistent": persistent},
    )


def test_a_monitor_is_a_background_command_until_it_ends(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    _append(
        path,
        [
            *_monitor(1, "mon-short", timeout_ms=60_000),
            *_monitor(3, "mon-ended", timeout_ms=3_600_000),
            *_monitor(5, "mon-stopped", timeout_ms=3_600_000),
            *_monitor(7, "mon-forever", timeout_ms=60_000, persistent=True),
            # An event is not an end.
            _row(
                "queue-operation",
                20,
                operation="enqueue",
                content="<task-notification><task-id>mon-ended</task-id>"
                "<event>line</event></task-notification>",
            ),
        ],
    )

    items = _items(path, _epoch(19, 0, 30))
    assert set(items) == {"mon-short", "mon-ended", "mon-stopped", "mon-forever"}
    assert {item.kind for item in items.values()} == {"command"}
    assert items["mon-short"].description == "watch mon-short"

    stopped: dict[str, object] = {"task_id": "mon-stopped", "task_type": "local_bash"}
    _append(
        path,
        [
            _row("queue-operation", 30, operation="enqueue", content=_notices("mon-ended")),
            *_tool(40, "halt", "TaskStop", {"task_id": "mon-stopped"}, result=stopped),
        ],
    )

    assert set(_items(path, _epoch(19, 30))) == {"mon-forever"}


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
    _subagent(transcript, "one")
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
            # The sub-agent records are read after the first report, which lists none of them.
            assert await cycle() == ("idle", False, {"bg-live"})
            assert await cycle() == ("idle", False, {"bg-live", "one"})
            command.kill()
            _ = command.wait()
            assert await cycle() == ("idle", False, {"one"})
        finished = _row("queue-operation", 20, operation="enqueue", content=_notices("one"))
        _append(transcript, [finished])
        assert await cycle() == ("idle", False, set())
        _subagent(transcript, "fg", toolUseId="fg", requestShape="foreground")
        _append(transcript, [_call(30, "fg", "Agent")])
        # A foreground sub-agent call is a foreground tool call, and the sub-agent runs.
        assert await cycle() == ("running", True, {"fg"})
        _append(transcript, [_result(31, "fg", status="completed")])
        assert await cycle() == ("running", True, set())


def test_a_row_without_a_stamp_does_not_date_later_history_at_the_read_time(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    _append(path, [{"type": "last-prompt"}, *_monitor(1, "mon", timeout_ms=60_000)])

    assert _items(path, _epoch(19, 30)) == {}
