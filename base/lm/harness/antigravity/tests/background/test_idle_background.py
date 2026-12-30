from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from base.api_contracts.harness.arp.events import (
    AssistantText,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.session import AgySession
from base.lm.harness.antigravity.tests.support import (
    seed_replay_history,
    start,
    trajectory_summary,
    write_summaries,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session import BackgroundKind


def _spawn_result(conversation_id: str, *, role: str | None = None) -> str:
    payload: dict[str, object] = {"conversationId": conversation_id}
    if role is not None:
        payload["subagentDescriptor"] = {"role": role, "typeName": "self"}
    return (
        "Created At: 2026-12-01T10:00:00+08:00\n"
        "Completed At: 2026-12-01T10:00:01+08:00\n"
        "Created the following subagent:\n"
        f"{json.dumps(payload)}\n"
        "The subagent will send you a message when it has completed its task."
    )


def _bg_cmd_result(task_id: str, description: str = "pytest -n 2") -> str:
    return (
        "Created At: 2026-12-01T10:00:00+08:00\n"
        f"Tool is running as a background task with task id: {task_id}\n"
        f"Task Description: {description}\n"
        f"Task logs are available at: file:///tmp/{task_id.replace('/', '_')}.log"
    )


def _append_jsonl(path: Path, *rows: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            _ = handle.write(json.dumps(row) + "\n")


def _planner_call(step: int, *calls: tuple[str, dict[str, object]]) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "input_tokens": 10,
        "cache_read_tokens": 0,
        "output_tokens": 5,
        "tool_calls": [{"name": name, "args": args} for name, args in calls],
    }


def _wake_row(step: int, sender: str, content: str) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "SYSTEM_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "content": (
            "<SYSTEM_MESSAGE>\n"
            f"[Message] timestamp=2026-12-27T01:30:00Z sender={sender} "
            f"priority=MESSAGE_PRIORITY_HIGH content={content}\n"
            "</SYSTEM_MESSAGE>"
        ),
    }


def _timer_launch_row(
    step: int, task_id: str, prompt: str, *, duration_seconds: int = 1500
) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "GENERIC",
        "source": "MODEL",
        "status": "RUNNING",
        "content": (
            "Created At: 2026-12-27T01:33:00+08:00\n"
            f"Tool is running as a background task with task id: {task_id}\n"
            f"Task Description: Timer: {duration_seconds}s, Prompt: {prompt}\n"
        ),
    }


def _echo_planner_frames(session: AgySession, *rows: Mapping[str, object]) -> None:
    for step, row in enumerate(rows):
        calls = row.get("tool_calls")
        if is_object_list(calls):
            for idx, call in enumerate(calls):
                if is_object_dict(call):
                    session._queue_output(
                        {
                            "sessionUpdate": "tool_call",
                            "toolCallId": f"echo-{step}-{idx}",
                            "name": call["name"],
                            "rawInput": call.get("args", {}),
                        }
                    )
        content = row.get("content")
        if isinstance(content, str) and content.strip():
            session._queue_output(
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": content},
                }
            )


def _write_idle_wakeup_chain_step1(record: Path, session_id: str) -> list[dict[str, object]]:
    planner = _planner_call(2, ("schedule", {"DurationSeconds": "1500", "Prompt": '"check-1"'}))
    reply: dict[str, object] = {
        "step_index": 4,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "input_tokens": 10,
        "cache_read_tokens": 0,
        "output_tokens": 3,
        "content": "MEIVA_HIDE_FROM_USER\nScheduled check-1",
    }
    _append_jsonl(
        record,
        _wake_row(1, f"{session_id}/task-0", "initial wake"),
        planner,
        _timer_launch_row(3, f"{session_id}/task-3", "check-1"),
        reply,
    )
    return [planner, reply]


def _write_idle_wakeup_chain_step2(record: Path, session_id: str) -> list[dict[str, object]]:
    planner = _planner_call(
        6,
        ("schedule", {"DurationSeconds": "1500", "Prompt": '"check-2"'}),
        ("run_command", {"CommandLine": '"long_eval.sh"', "toolSummary": '"Eval"'}),
        ("invoke_subagent", {"Role": '"Idle Helper"', "TypeName": '"self"'}),
    )
    reply: dict[str, object] = {
        "step_index": 10,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "input_tokens": 12,
        "cache_read_tokens": 0,
        "output_tokens": 4,
        "content": "MEIVA_HIDE_FROM_USER\nChained tasks started",
    }
    _append_jsonl(
        record,
        _wake_row(5, f"{session_id}/task-3", "check-1"),
        planner,
        _timer_launch_row(7, f"{session_id}/task-7", "check-2"),
        {
            "step_index": 8,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "RUNNING",
            "content": _bg_cmd_result(f"{session_id}/task-8", "long_eval.sh"),
        },
        {
            "step_index": 9,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "DONE",
            "content": _spawn_result("idle-child", role="Idle Helper"),
        },
        reply,
    )
    return [planner, reply]


def _write_idle_cleanup_rows(record: Path, session_id: str) -> None:
    _append_jsonl(
        record,
        _planner_call(
            12,
            ("manage_task", {"Action": '"kill"', "TaskId": f'"{session_id}/task-8"'}),
            ("manage_subagents", {"Action": '"kill"', "ConversationIds": '["idle-child"]'}),
        ),
        {
            "step_index": 13,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "DONE",
            "content": (
                f'Created At: 2026-12-27T01:35:00+08:00\nTask "{session_id}/task-8" cancelled.'
            ),
        },
        {
            "step_index": 14,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "DONE",
            "content": "Created At: 2026-12-27T01:35:00+08:00\nSuccessfully killed 1 subagent(s).",
        },
        _planner_call(
            15, ("manage_task", {"Action": '"kill"', "TaskId": f'"{session_id}/task-7"'})
        ),
        {
            "step_index": 16,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "DONE",
            "content": (
                f'Created At: 2026-12-27T01:35:01+08:00\nTask "{session_id}/task-7" cancelled.'
            ),
        },
    )


def _assert_round1(session: AgySession, sid: str, now1: float) -> None:
    [sched1] = session.background_work().items
    assert (sched1.kind, sched1.item_id) == (BackgroundKind.SCHEDULE, f"{sid}/task-3")
    assert (sched1.scheduled_at, sched1.until) == (now1 + 1500.0, now1 + 1530.0)
    assert session._projection is not None and not session._projection.has_undrained_native


def _assert_round2(session: AgySession, events: Sequence[object], sid: str, now2: float) -> None:
    items = {item.item_id: item for item in session.background_work().items}
    assert set(items) == {f"{sid}/task-7", f"{sid}/task-8", "idle-child"}
    sched2 = items[f"{sid}/task-7"]
    assert (sched2.kind, sched2.scheduled_at, sched2.until) == (
        BackgroundKind.SCHEDULE,
        now2 + 1500.0,
        now2 + 1530.0,
    )
    assert items[f"{sid}/task-8"].kind is BackgroundKind.COMMAND
    assert items["idle-child"].kind is BackgroundKind.AGENT
    assert not any(isinstance(e, ToolUse | ToolResult) for e in events)
    assert session._projection is not None and not session._projection.has_undrained_native


async def test_idle_background_turn_tracks_schedule_command_subagent_and_foreground_switch(
    tmp_path: Path,
) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    harness = await start(tmp_path, clock=clock, reply_seconds=30.0)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("init", "next")])
        init_done = await harness.wait_for_type(TurnCompleted)
        sid = session.session_id
        assert sid is not None
        record = transcript_path(sid, home=harness.home)
        assert record is not None

        now1 = wall.now().timestamp()
        _echo_planner_frames(session, *_write_idle_wakeup_chain_step1(record, sid))
        session._replay_idle()
        _ = await harness.wait_for_type(TurnCompleted, lambda e: "check-1" in e.text)
        _assert_round1(session, sid, now1)

        wall.advance(10.0)
        now2 = wall.now().timestamp()
        write_summaries(tmp_path, {"idle-child": trajectory_summary(sid, running=True)})
        _echo_planner_frames(session, *_write_idle_wakeup_chain_step2(record, sid))
        session._replay_idle()
        _ = await harness.wait_for_type(TurnCompleted, lambda e: "Chained tasks" in e.text)
        _assert_round2(session, harness.events, sid, now2)
        # The spawn makes the session ask the CLI for its sub-agents. The answer changes nothing.
        if (refresh := session._background._descendant_task) is not None:
            _ = await asyncio.wait((refresh,))
        _assert_round2(session, harness.events, sid, now2)

        await session.deliver([HarnessInput.of("fg", "next")])
        _ = await harness.wait_for_type(
            TurnCompleted, lambda e: e.text == "OK" and e.turn_id != init_done.turn_id
        )
        assert sorted(i.item_id or "" for i in session.background_work().items) == [
            f"{sid}/task-7",
            f"{sid}/task-8",
            "idle-child",
        ]

        _write_idle_cleanup_rows(record, sid)
        session._idle_replies.pending = True
        session._replay_idle()
        assert session.background_work().items == ()
        assert session._idle_replies.activity_offset == len(session.transcript().rows)
        assert not (
            session._idle_replies._running_tool_rows or session._idle_replies._running_notice_rows
        )
    finally:
        await harness.stop()


async def test_native_reply_arming_a_future_timer_allows_foreground_input(tmp_path: Path) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    harness = await start(tmp_path, clock=clock)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("init", "next")])
        initial = await harness.wait_for_type(TurnCompleted)
        sid = session.session_id
        assert sid is not None
        record = transcript_path(sid, home=harness.home)
        assert record is not None
        base = len(session.transcript().rows)
        task_id = f"{sid}/task-{base + 2}"
        planner = _planner_call(
            base + 1, ("schedule", {"DurationSeconds": "6360", "Prompt": '"check later"'})
        )
        reply = {**_planner_call(base + 3), "content": "OK"}
        _append_jsonl(
            record,
            _wake_row(base, f"{sid}/task-0", "initial wake"),
            planner,
            _timer_launch_row(base + 2, task_id, "check later", duration_seconds=6360),
            reply,
        )
        _echo_planner_frames(session, planner)
        session._replay_idle()
        native = await harness.wait_for_type(TurnStarted, lambda e: e.origin is TurnOrigin.HARNESS)
        _ = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == native.turn_id)
        [timer] = session.background_work().items
        assert (timer.item_id, timer.scheduled_at) == (task_id, wall.now().timestamp() + 6360)
        assert session._projection is not None and session._projection.has_undrained_native

        async with asyncio.timeout(3):
            await session.deliver([HarnessInput.of("followup", "next")])
            start_event = await harness.wait_for_type(
                TurnStarted, lambda e: e.origin is TurnOrigin.INPUT and e.keys == ("followup",)
            )
            _ = await harness.wait_for_prompts(2)
            done = await harness.wait_for_type(
                TurnCompleted, lambda e: e.turn_id == start_event.turn_id
            )
        assert done.text == "OK" and not done.usage_uncertain
        assert done.generation == native.generation
        assert [
            e.text
            for e in harness.events
            if isinstance(e, AssistantText) and e.turn_id == done.turn_id
        ] == ["OK"]
        assert session.background_work().items == (timer,)

        # The delayed original echo drains without publishing the native reply again.
        _echo_planner_frames(session, reply)
        session._replay_idle()
        assert session._projection is not None and not session._projection.has_undrained_native

        wall.advance(6360)
        wake = len(session.transcript().rows)
        timer_reply = {**_planner_call(wake + 1), "content": "Timer fired"}
        _append_jsonl(record, _wake_row(wake, task_id, "check later"), timer_reply)
        _echo_planner_frames(session, timer_reply)
        session._replay_idle()
        fired = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "Timer fired")
        assert fired.generation == native.generation and not session.background_work().items
        assert [e.turn_id for e in harness.events if isinstance(e, TurnStarted)] == [
            initial.turn_id,
            native.turn_id,
            done.turn_id,
            fired.turn_id,
        ]
    finally:
        await harness.stop()


async def test_idle_frameless_append_tracked_and_resumed_prefix_not_scanned(
    tmp_path: Path,
) -> None:
    seed_replay_history(tmp_path)
    home = tmp_path / "home"
    record = transcript_path("conv-acp", home=home)
    assert record is not None
    _append_jsonl(
        record,
        _planner_call(10, ("schedule", {"DurationSeconds": "1500", "Prompt": '"historical"'})),
        _timer_launch_row(11, "conv-acp/task-11", "historical"),
    )
    harness = await start(tmp_path, resume="conv-acp")
    try:
        session = harness.session
        assert session.background_work().items == ()
        session._observe_idle_activity(session.transcript())
        assert session.background_work().items == ()

        session._idle_replies.pending = True
        session._replay_idle()
        assert session.background_work().items == ()

        base_len = len(session.transcript().rows)
        _append_jsonl(
            record,
            _planner_call(base_len, ("schedule", {"DurationSeconds": "900", "Prompt": '"fresh"'})),
            _timer_launch_row(base_len + 1, f"conv-acp/task-{base_len + 1}", "fresh"),
        )
        session._observe_idle_activity(session.transcript())
        [fresh] = session.background_work().items
        assert fresh.kind is BackgroundKind.SCHEDULE
        assert fresh.item_id == f"conv-acp/task-{base_len + 1}"
    finally:
        await harness.stop()


async def test_idle_running_command_sync_completion_and_status_list_reconcile(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("init", "next")])
        _ = await harness.wait_for_type(TurnCompleted)
        sid = session.session_id
        assert sid is not None
        record = transcript_path(sid, home=harness.home)
        assert record is not None

        cmd_row: dict[str, object] = {
            "step_index": 2,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "RUNNING",
            "content": _bg_cmd_result(f"{sid}/task-2", "quick.sh"),
        }
        _append_jsonl(
            record, _planner_call(1, ("run_command", {"CommandLine": '"quick.sh"'})), cmd_row
        )
        session._observe_idle_activity(session.transcript())
        assert [i.item_id for i in session.background_work().items] == [f"{sid}/task-2"]

        sync_done: dict[str, object] = {
            "step_index": 2,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "DONE",
            "content": (
                "Created At: 2026-12-27T01:33:00+08:00\n"
                "Completed At: 2026-12-27T01:33:01+08:00\n"
                "Command exited with code 0.\n\nCommand output:\nok"
            ),
        }
        _ = record.write_text(
            record.read_text(encoding="utf-8").replace(json.dumps(cmd_row), json.dumps(sync_done)),
            encoding="utf-8",
        )
        session._observe_idle_activity(session.transcript())
        assert session.background_work().items == ()
        assert not session._idle_replies._running_command_rows
    finally:
        await harness.stop()


async def test_begin_observes_idle_activity_written_before_foreground_turn(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("init", "next")])
        init_done = await harness.wait_for_type(TurnCompleted)
        sid = session.session_id
        assert sid is not None
        record = transcript_path(sid, home=harness.home)
        assert record is not None

        # Append idle schedule directly before deliver() without calling _watch() or _replay_idle().
        base = len(session.transcript().rows)
        _append_jsonl(
            record,
            _planner_call(base, ("schedule", {"DurationSeconds": "1500", "Prompt": '"gap"'})),
            _timer_launch_row(base + 1, f"{sid}/task-{base + 1}", "gap"),
        )
        await session.deliver([HarnessInput.of("fg", "next")])
        _ = await harness.wait_for_type(
            TurnCompleted, lambda e: e.text == "OK" and e.turn_id != init_done.turn_id
        )
        [item] = session.background_work().items
        assert (item.kind, item.item_id) == (BackgroundKind.SCHEDULE, f"{sid}/task-{base + 1}")
    finally:
        await harness.stop()


async def test_fail_prompt_turn_resets_idle_replies_past_failed_foreground_rows(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("init", "next")])
        _ = await harness.wait_for_type(TurnCompleted)
        sid = session.session_id
        assert sid is not None
        record = transcript_path(sid, home=harness.home)
        assert record is not None

        await session.deliver([HarnessInput.of("hold", "hold")])
        _ = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        base = len(session.transcript().rows)
        _append_jsonl(
            record,
            _planner_call(base, ("schedule", {"DurationSeconds": "600", "Prompt": '"old-fg"'})),
            _timer_launch_row(base + 1, f"{sid}/task-{base + 1}", "old-fg"),
        )
        session._fail_prompt_turn(RuntimeError("boom"))
        assert session._idle_replies.activity_offset == len(session.transcript().rows)
        session._observe_idle_activity(session.transcript())
        assert session.background_work().items == ()
    finally:
        await harness.stop()


async def test_idle_cursor_handles_generating_planner_and_pending_tool_status(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("init", "next")])
        _ = await harness.wait_for_type(TurnCompleted)
        sid = session.session_id
        assert sid is not None
        record = transcript_path(sid, home=harness.home)
        assert record is not None
        base = len(session.transcript().rows)

        planner_gen: dict[str, object] = {
            "step_index": base,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "GENERATING",
            "tool_calls": [],
        }
        cmd_wait: dict[str, object] = {
            "step_index": base + 1,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "RUNNING",
            "content": "Created At: 2026-12-27T01:33:00+08:00\nRunning...",
        }
        pending_spawn: dict[str, object] = {
            "step_index": base + 2,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "PENDING",
            "content": "",
        }
        _append_jsonl(record, planner_gen)
        session._observe_idle_activity(session.transcript())
        assert session._idle_replies._activity_planner_index == base

        # Planner updates in-place to DONE with tool_calls while cmd has no banner and spawn is PENDING.
        planner_done = _planner_call(
            base,
            ("run_command", {"CommandLine": '"late.sh"'}),
            ("invoke_subagent", {"Role": '"Late Child"', "TypeName": '"self"'}),
        )
        _ = record.write_text(
            record.read_text(encoding="utf-8").replace(
                json.dumps(planner_gen), json.dumps(planner_done)
            ),
            encoding="utf-8",
        )
        _append_jsonl(record, cmd_wait, pending_spawn)
        session._observe_idle_activity(session.transcript())
        assert session.background_work().items == ()
        assert base + 1 in session._idle_replies._pending_launch_rows
        assert base + 2 in session._idle_replies._running_tool_rows

        # cmd gains launch banner while still RUNNING; spawn reaches DONE.
        cmd_launched: dict[str, object] = {
            **cmd_wait,
            "content": _bg_cmd_result(f"{sid}/task-{base + 1}", "late.sh"),
        }
        spawn_done: dict[str, object] = {
            **pending_spawn,
            "status": "DONE",
            "content": _spawn_result("late-child", role="Late Child"),
        }
        text = record.read_text(encoding="utf-8")
        text = text.replace(json.dumps(cmd_wait), json.dumps(cmd_launched))
        text = text.replace(json.dumps(pending_spawn), json.dumps(spawn_done))
        _ = record.write_text(text, encoding="utf-8")
        session._observe_idle_activity(session.transcript())
        assert sorted(i.item_id or "" for i in session.background_work().items) == [
            f"{sid}/task-{base + 1}",
            "late-child",
        ]
        assert not session._idle_replies._pending_launch_rows
        assert not session._idle_replies._running_tool_rows
    finally:
        await harness.stop()


async def test_idle_cursor_handles_late_schedule_banner_file_swap_and_truncation(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("init", "next")])
        _ = await harness.wait_for_type(TurnCompleted)
        sid = session.session_id
        assert sid is not None
        record = transcript_path(sid, home=harness.home)
        assert record is not None
        sched_base = len(session.transcript().rows)
        sched_wait: dict[str, object] = {
            "step_index": sched_base + 1,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "RUNNING",
            "content": "Created At: 2026-12-27T01:34:00+08:00\nScheduling...",
        }
        _append_jsonl(
            record,
            _planner_call(
                sched_base, ("schedule", {"DurationSeconds": "1500", "Prompt": '"late-t"'})
            ),
            sched_wait,
        )
        session._observe_idle_activity(session.transcript())
        assert session.background_work().items == ()
        assert sched_base + 1 in session._idle_replies._pending_launch_rows

        # Atomic rename changes inode/file_id with >= rows: preserves pending launch and catches banner.
        swapped = record.with_suffix(".tmp")
        _ = swapped.write_text(
            record.read_text(encoding="utf-8").replace(
                json.dumps(sched_wait),
                json.dumps(
                    _timer_launch_row(sched_base + 1, f"{sid}/task-{sched_base + 1}", "late-t")
                ),
            ),
            encoding="utf-8",
        )
        _ = swapped.replace(record)
        session._observe_idle_activity(session.transcript())
        assert [i.item_id for i in session.background_work().items] == [
            f"{sid}/task-{sched_base + 1}"
        ]

        # Truncation (< activity_offset) clears in-flight state and resets cursor to len(rows).
        session._idle_replies._running_tool_rows[99] = sched_base
        _ = record.write_text(
            json.dumps(_wake_row(0, f"{sid}/task-0", "fresh")) + "\n", encoding="utf-8"
        )
        session._observe_idle_activity(session.transcript())
        assert session._idle_replies.activity_offset == 1
        assert not session._idle_replies._running_tool_rows
        assert session._idle_replies._activity_planner_index is None
    finally:
        await harness.stop()


def _observe_idle_count(session: AgySession, sid: str) -> int:
    progress_calls = 0

    def mark() -> None:
        nonlocal progress_calls
        progress_calls += 1

    session._subagents.observe_idle(
        session._idle_replies,
        session.transcript(),
        sid,
        limit=session.config.max_buffered_events,
        on_tool=session._background.observe_tool,
        on_command=session._background.observe_launched_command,
        on_command_done=session._background.observe_completed_command,
        on_command_notice=session._background.observe_command_notice,
        on_schedule=lambda task_id, args: session._background.observe_launched_schedule(
            task_id, args, detached=True
        ),
        on_progress=mark,
    )
    return progress_calls


def _replace_row(record: Path, old: Mapping[str, object], new: Mapping[str, object]) -> None:
    _ = record.write_text(
        record.read_text(encoding="utf-8").replace(json.dumps(old), json.dumps(new)),
        encoding="utf-8",
    )


def _check_planner_and_generic_progress(
    session: AgySession, sid: str, record: Path, base: int, path: Path
) -> None:
    planner_gen: dict[str, object] = {
        "step_index": base + 1,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "GENERATING",
        "tool_calls": [],
    }
    _append_jsonl(record, _wake_row(base, f"{sid}/task-0", "tick"), planner_gen)
    assert _observe_idle_count(session, sid) == 1
    assert _observe_idle_count(session, sid) == 0

    planner_done = _planner_call(base + 1, ("read_file", {"Path": str(path)}))
    _replace_row(record, planner_gen, planner_done)
    assert _observe_idle_count(session, sid) == 1
    assert _observe_idle_count(session, sid) == 0

    read_running: dict[str, object] = {
        "step_index": base + 2,
        "type": "GENERIC",
        "source": "MODEL",
        "status": "RUNNING",
    }
    _append_jsonl(record, read_running)
    assert _observe_idle_count(session, sid) == 1
    assert base + 2 in session._idle_replies._running_progress_rows
    assert _observe_idle_count(session, sid) == 0

    _replace_row(record, read_running, {**read_running, "status": "DONE"})
    assert _observe_idle_count(session, sid) == 1
    assert not session._idle_replies._running_progress_rows
    assert _observe_idle_count(session, sid) == 0


async def test_observe_idle_reports_progress_for_new_and_updated_rows_only(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("init", "next")])
        _ = await harness.wait_for_type(TurnCompleted)
        sid = session.session_id
        assert sid is not None
        record = transcript_path(sid, home=harness.home)
        assert record is not None
        base = len(session.transcript().rows)

        assert _observe_idle_count(session, sid) == 0
        _check_planner_and_generic_progress(session, sid, record, base, tmp_path / "a.py")

        # Truncation resets state without reporting progress.
        _ = record.write_text(
            json.dumps(_wake_row(0, f"{sid}/task-0", "truncated")) + "\n", encoding="utf-8"
        )
        assert _observe_idle_count(session, sid) == 0
        assert session._idle_replies._activity_planner_status is None
    finally:
        await harness.stop()
