from __future__ import annotations

import json
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from base.api_contracts.harness.arp.events import (
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.antigravity.background import (
    BackgroundCommands,
    BackgroundState,
    BackgroundSubagents,
    parent_background_commands,
    parent_completed_commands,
)
from base.lm.harness.antigravity.tests.support import start
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session import BackgroundKind

NOW = 1_794_329_400.0
CHILD_A = "00000000-0000-4000-8000-00000000f026"
CHILD_B = "00000000-0000-4000-a000-00000000f012"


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


@contextmanager
def _open_spy(*paths: Path) -> Generator[list[str]]:
    opened: list[str] = []
    watched = set(map(str, paths))

    def hook(event: str, args: tuple[object, ...]) -> None:
        if event == "open" and isinstance(args[0], str) and args[0] in watched:
            opened.append(args[0])

    sys.addaudithook(hook)
    try:
        yield opened
    finally:
        watched.clear()


def test_subagent_spawn_callback_rewake_and_silence_expiry() -> None:
    work = BackgroundSubagents(silence_seconds=120.0)
    work = work.observe_tool(
        ToolUse(
            "t1",
            "s1",
            "invoke_subagent",
            {"Role": "Mechanistic Rule Parser", "TypeName": "self", "Prompt": "parse"},
        ),
        now=NOW,
    )
    work = work.observe_tool(
        ToolResult("t1", "s1", is_error=False, content=_spawn_result(CHILD_A)),
        now=NOW,
    )
    [item] = work.pending_at(NOW)
    assert item.kind is BackgroundKind.AGENT
    assert item.item_id == CHILD_A
    assert not item.parent_id
    assert "Mechanistic Rule Parser" in item.description
    assert item.item_id == CHILD_A
    assert item.until == NOW + 120.0

    work = work.observe_notice(CHILD_A)
    assert not work.pending_at(NOW + 10)

    work = work.observe_tool(
        ToolUse("t2", "m1", "send_message", {"Recipient": CHILD_A, "Message": "run step 2"}),
        now=NOW + 20,
    )
    work = work.observe_tool(
        ToolResult("t2", "m1", is_error=False, content=f'Message sent to "{CHILD_A}".'),
        now=NOW + 20,
    )
    [woken] = work.pending_at(NOW + 20)
    assert woken.kind is BackgroundKind.AGENT
    assert "Mechanistic Rule Parser" in woken.description
    assert woken.until == NOW + 140.0

    assert not work.pending_at(NOW + 140.0)
    pruned = work.prune(NOW + 140.0)
    assert not pruned.pending_at(NOW + 139.0)


def test_subagent_failed_spawn_and_resumed_send_message_label_lookup() -> None:
    work = BackgroundSubagents()
    work = work.observe_tool(
        ToolUse("t1", "s1", "invoke_subagent", {"Role": "Broken", "TypeName": "self"}),
        now=NOW,
    )
    work = work.observe_tool(ToolResult("t1", "s1", is_error=True, content="failed"), now=NOW)
    assert not work.pending_at(NOW)

    work = work.observe_tool(
        ToolUse("t2", "m1", "send_message", {"Recipient": CHILD_B, "Message": "continue"}),
        now=NOW,
    )
    work = work.observe_tool(
        ToolResult("t2", "m1", is_error=False, content=f'Message sent to "{CHILD_B}".'),
        now=NOW,
        child_label=lambda cid: "Circuit Analyst" if cid == CHILD_B else None,
    )
    [item] = work.pending_at(NOW)
    assert "Circuit Analyst" in item.description
    assert item.item_id == CHILD_B

    before = work
    work = work.observe_tool(
        ToolUse("t2", "m2", "send_message", {"Recipient": "", "Message": "x"}), now=NOW
    )
    work = work.observe_tool(ToolResult("t2", "m2", is_error=False, content="ok"), now=NOW)
    assert work.pending_at(NOW) == before.pending_at(NOW)


def test_manage_subagents_list_reconciles_authoritatively_and_kill_prevents_resurrection() -> None:
    work = BackgroundSubagents(silence_seconds=300.0)
    work = work.observe_tool(
        ToolUse("t1", "s1", "invoke_subagent", {"Role": "Stale Worker"}), now=NOW
    )
    work = work.observe_tool(
        ToolResult("t1", "s1", is_error=False, content=_spawn_result("stale-conv")), now=NOW
    )

    snapshot = json.dumps(
        [
            {"role": "Rule Parser", "type": "self", "conversationId": CHILD_A, "state": "running"},
            {
                "role": "Sweep Worker",
                "type": "self",
                "conversationId": CHILD_B,
                "state": "waiting_for_dependents",
            },
            {"role": "Done Worker", "type": "self", "conversationId": "idle-conv", "state": "idle"},
            {
                "role": "Failed Worker",
                "type": "self",
                "conversationId": "err-conv",
                "state": "errored",
            },
        ]
    )
    work = work.observe_tool(
        ToolUse("t2", "l1", "manage_subagents", {"Action": "list"}), now=NOW + 10
    )
    work = work.observe_tool(
        ToolResult(
            "t2",
            "l1",
            is_error=False,
            content=f"You have 4 active subagent(s):\n{snapshot}",
        ),
        now=NOW + 10,
    )
    listed = work.pending_at(NOW + 10)
    active = tuple(item for item in listed if item.kind is BackgroundKind.AGENT)
    assert len(active) == 2
    assert any(item.item_id == CHILD_A and "Rule Parser" in item.description for item in active)
    assert any(item.item_id == CHILD_B and "Sweep Worker" in item.description for item in active)

    unparsed = work.observe_tool(
        ToolUse("t2", "l-bad", "manage_subagents", {"Action": "list"}), now=NOW + 15
    )
    unparsed = unparsed.observe_tool(
        ToolResult("t2", "l-bad", is_error=False, content="unexpected text"), now=NOW + 15
    )
    assert unparsed.pending_at(NOW + 15) == listed

    work = work.observe_tool(
        ToolUse("t3", "k1", "manage_subagents", {"Action": "kill", "ConversationIds": [CHILD_A]}),
        now=NOW + 20,
    )
    work = work.observe_tool(
        ToolResult("t3", "k1", is_error=False, content="Successfully killed 1 subagent(s)."),
        now=NOW + 20,
    )
    remaining, _waiting = work.pending_at(NOW + 20)
    assert remaining.item_id == CHILD_B

    late = work.observe_tool(
        ToolUse("t3", "s-late", "invoke_subagent", {"Role": "Rule Parser"}), now=NOW + 25
    )
    late = late.observe_tool(
        ToolResult("t3", "s-late", is_error=False, content=_spawn_result(CHILD_A)), now=NOW + 25
    )
    assert [item.parent_id for item in late.pending_at(NOW + 25)].count(None) == 1

    work = work.observe_tool(
        ToolUse("t4", "ka", "manage_subagents", {"Action": "kill_all"}), now=NOW + 30
    )
    work = work.observe_tool(
        ToolResult("t4", "ka", is_error=False, content="Successfully killed 1 subagent(s)."),
        now=NOW + 30,
    )
    assert not work.pending_at(NOW + 30)

    reloaded = BackgroundSubagents().observe_tool(
        ToolUse("t5", "s2", "invoke_subagent", {"Role": "Temp"}), now=NOW
    )
    reloaded = reloaded.observe_tool(
        ToolResult("t5", "s2", is_error=False, content=_spawn_result("temp-conv")), now=NOW
    )
    assert reloaded.pending_at(NOW)
    reloaded = reloaded.observe_tool(
        ToolUse("t5", "l0", "manage_subagents", {"Action": "list"}), now=NOW + 5
    )
    reloaded = reloaded.observe_tool(
        ToolResult("t5", "l0", is_error=False, content="You have 0 active subagent(s)."),
        now=NOW + 5,
    )
    assert not reloaded.pending_at(NOW + 5)


def test_background_commands_track_normal_and_daemon_and_ignore_sync() -> None:
    work = BackgroundCommands(command_ttl_seconds=600.0, daemon_ttl_seconds=3600.0)

    work = work.observe_tool(
        ToolUse("t1", "c-sync", "run_command", {"CommandLine": "echo hi", "toolSummary": "Echo"}),
        now=NOW,
    )
    work = work.observe_tool(
        ToolResult("t1", "c-sync", is_error=False, content="Command exited with code 0.\nhi"),
        now=NOW,
    )
    assert not work.pending_at(NOW)

    work = work.observe_tool(
        ToolUse(
            "t1",
            "c-bg",
            "run_command",
            {"CommandLine": "uv run pytest -n 2", "toolSummary": "Run tests"},
        ),
        now=NOW,
    )
    work = work.observe_tool(
        ToolResult("t1", "c-bg", is_error=False, content=_bg_cmd_result("conv/task-10")),
        now=NOW,
    )

    work = work.observe_tool(
        ToolUse(
            "t1",
            "c-daemon",
            "run_command",
            {
                "CommandLine": "python3 -m http.server 8765",
                "toolSummary": "Static server",
                "IsDaemon": True,
            },
        ),
        now=NOW,
    )
    work = work.observe_tool(
        ToolResult("t1", "c-daemon", is_error=False, content=_bg_cmd_result("conv/task-11")),
        now=NOW,
    )

    items = work.pending_at(NOW)
    assert len(items) == 2
    normal, daemon = items
    assert normal.kind is BackgroundKind.COMMAND
    assert normal.item_id == "conv/task-10"
    assert "Run tests: uv run pytest -n 2" in normal.description
    assert normal.until == NOW + 600.0
    assert daemon.kind is BackgroundKind.COMMAND
    assert daemon.item_id == "conv/task-11"
    assert daemon.description.startswith("[daemon] Static server:")
    assert daemon.until == NOW + 3600.0

    [still_daemon] = work.pending_at(NOW + 600.0)
    assert still_daemon == daemon
    assert not work.pending_at(NOW + 3600.0)


def test_background_commands_reconcile_on_manage_task_and_notices() -> None:
    work = BackgroundCommands(command_ttl_seconds=300.0)
    work = work.observe_tool(
        ToolUse("t1", "c1", "run_command", {"CommandLine": "train.sh"}), now=NOW
    )
    work = work.observe_tool(
        ToolResult("t1", "c1", is_error=False, content=_bg_cmd_result("conv/task-10", "train.sh")),
        now=NOW,
    )
    work = work.observe_tool(
        ToolUse("t1", "c2", "run_command", {"CommandLine": "eval.sh"}), now=NOW
    )
    work = work.observe_tool(
        ToolResult("t1", "c2", is_error=False, content=_bg_cmd_result("conv/task-11", "eval.sh")),
        now=NOW,
    )

    work = work.observe_notice(
        "conv/task-10",
        "Background command is still running after 120s: train.sh",
        now=NOW + 120,
    )
    work = work.observe_notice(
        "conv/task-12",
        "Background command is still running after 60s: bench.sh",
        now=NOW + 120,
    )
    by_desc = {item.description: item.until for item in work.pending_at(NOW + 120)}
    assert by_desc["train.sh"] == NOW + 420.0
    assert by_desc["bench.sh"] == NOW + 420.0

    work = work.observe_tool(
        ToolUse("t2", "st1", "manage_task", {"Action": "status", "TaskId": "conv/task-10"}),
        now=NOW + 150,
    )
    work = work.observe_tool(
        ToolResult("t2", "st1", is_error=False, content="Task: conv/task-10\nStatus: RUNNING\n"),
        now=NOW + 150,
    )
    assert any(
        item.description == "train.sh" and item.until == NOW + 450.0
        for item in work.pending_at(NOW + 150)
    )

    work = work.observe_tool(
        ToolUse("t2", "st2", "manage_task", {"Action": "status", "TaskId": "conv/task-11"}),
        now=NOW + 155,
    )
    work = work.observe_tool(
        ToolResult("t2", "st2", is_error=False, content="Task: conv/task-11\nStatus: DONE\n"),
        now=NOW + 155,
    )
    assert all("eval.sh" not in item.description for item in work.pending_at(NOW + 155))

    list_json = json.dumps(
        [
            {
                "taskId": "conv/task-10",
                "toolName": "run_command",
                "toolSummary": "Train",
                "description": "train.sh",
            },
            {
                "taskId": "conv/task-99",
                "toolName": "schedule",
                "description": "timer",
            },
            {
                "taskId": "conv/task-15",
                "toolName": "run_command",
                "toolSummary": "Build wheel",
                "description": "uv build",
            },
        ]
    )
    work = work.observe_tool(ToolUse("t3", "ml1", "manage_task", {"Action": "list"}), now=NOW + 160)
    work = work.observe_tool(
        ToolResult(
            "t3",
            "ml1",
            is_error=False,
            content=f"You have 3 background task(s) currently running:\n{list_json}",
        ),
        now=NOW + 160,
    )
    descs = {item.description for item in work.pending_at(NOW + 160)}
    assert descs == {"train.sh", "Build wheel: uv build"}

    work = work.observe_notice(
        "conv/task-10",
        'Task id "conv/task-10" finished with result:\nCommand exited with code 0.',
        now=NOW + 170,
    )
    assert {item.description for item in work.pending_at(NOW + 170)} == {"Build wheel: uv build"}

    work = work.observe_tool(
        ToolUse("t4", "mk1", "manage_task", {"Action": "kill", "TaskId": "conv/task-15"}),
        now=NOW + 180,
    )
    work = work.observe_tool(
        ToolResult("t4", "mk1", is_error=False, content='Task "conv/task-15" cancelled.'),
        now=NOW + 180,
    )
    assert not work.pending_at(NOW + 180)
    resurrected = work.observe_launched(
        "conv/task-15", {"CommandLine": "uv build"}, _bg_cmd_result("conv/task-15"), now=NOW + 185
    )
    assert not resurrected.pending_at(NOW + 185)

    seeded = BackgroundCommands().observe_launched(
        "conv/task-20", {"CommandLine": "sleep 60"}, _bg_cmd_result("conv/task-20"), now=NOW
    )
    assert seeded.pending_at(NOW)
    seeded = seeded.observe_tool(ToolUse("t5", "ml0", "manage_task", {"Action": "list"}), now=NOW)
    seeded = seeded.observe_tool(
        ToolResult(
            "t5", "ml0", is_error=False, content="No background tasks are currently running."
        ),
        now=NOW,
    )
    assert not seeded.pending_at(NOW)


def test_parent_background_commands_extracts_only_run_command_launches() -> None:
    rows: list[dict[str, object]] = [
        {
            "step_index": 10,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pytest", "toolSummary": "Tests"}},
                {"name": "schedule", "args": {"DurationSeconds": 60, "Prompt": "check"}},
            ],
        },
        {
            "step_index": 11,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": _bg_cmd_result("conv/task-11", "pytest"),
        },
        {
            "step_index": 12,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": _bg_cmd_result("conv/task-12", "check"),
        },
    ]
    extracted = list(parent_background_commands(rows))
    assert len(extracted) == 1
    task_id, args, content = extracted[0]
    assert task_id == "conv/task-11"
    assert args["CommandLine"] == "pytest"
    assert "conv/task-11" in content


def test_background_state_deduplicates_notice_rows_across_foreground_and_native_reply() -> None:
    state = BackgroundState.configured(subagent_silence_seconds=300.0)
    state, _, _ = state.observe_tool(
        ToolUse("t1", "s1", "invoke_subagent", {"Role": "Rule Parser"}),
        now=NOW,
        mono=10.0,
    )
    state, _, _ = state.observe_tool(
        ToolResult("t1", "s1", is_error=False, content=_spawn_result(CHILD_A)),
        now=NOW,
        mono=10.0,
    )
    assert len(state.pending_at(NOW)) == 1

    state, _, changed = state.observe_notice(CHILD_A, "done step 1", now=NOW + 5, row_index=12)
    assert changed and not state.pending_at(NOW + 5)

    state, _, _ = state.observe_tool(
        ToolUse("t2", "m1", "send_message", {"Recipient": CHILD_A, "Message": "step 2"}),
        now=NOW + 6,
        mono=16.0,
    )
    state, _, _ = state.observe_tool(
        ToolResult("t2", "m1", is_error=False, content=f'Message sent to "{CHILD_A}".'),
        now=NOW + 6,
        mono=16.0,
    )
    assert len(state.pending_at(NOW + 6)) == 1

    state, _, changed_again = state.observe_notice(
        CHILD_A, "done step 1", now=NOW + 7, row_index=12
    )
    assert not changed_again
    assert len(state.pending_at(NOW + 7)) == 1


async def test_session_tracks_spawned_subagent_through_callback_without_opening_child(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "registry")
    harness = await start(tmp_path, registry=registry)
    child_record = (
        harness.home
        / ".gemini/antigravity-cli/brain/child-conv/.system_generated/logs/transcript_full.jsonl"
    )
    child_record.parent.mkdir(parents=True, exist_ok=True)
    _ = child_record.write_text(
        '{"type":"PLANNER_RESPONSE","content":"SECRET"}\n', encoding="utf-8"
    )
    try:
        with _open_spy(child_record) as opened:
            await harness.session.deliver([HarnessInput.of("delegate", "delegate-now")])
            _ = await harness.wait_for_type(TurnCompleted)

            [active] = harness.session.background_work().items
            assert active.kind is BackgroundKind.AGENT
            assert "Task Runner" in active.description
            assert active.item_id == "child-conv"

            harness.release("return-to-parent")
            wake = await harness.wait_for_type(
                TurnStarted,
                lambda e: e.origin is TurnOrigin.HARNESS and e.detail == "child-conv",
            )
            _ = await harness.wait_for_type(TurnCompleted, lambda e: e.turn_id == wake.turn_id)

            assert not harness.session.background_work().items
            assert opened == []
    finally:
        await harness.stop()


async def test_foreground_interrupt_keeps_background_command_and_subagent_alive(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        session = harness.session
        await session.deliver([HarnessInput.of("hold", "hold")])
        fg_tool = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        session._background.observe_tool(
            ToolUse(fg_tool.turn_id, "bg-cmd", "run_command", {"CommandLine": "long_job.sh"})
        )
        session._background.observe_tool(
            ToolResult(
                fg_tool.turn_id, "bg-cmd", is_error=False, content=_bg_cmd_result("conv-acp/task-7")
            )
        )
        session._background.observe_tool(
            ToolUse(fg_tool.turn_id, "bg-sub", "invoke_subagent", {"Role": "Researcher"})
        )
        session._background.observe_tool(
            ToolResult(fg_tool.turn_id, "bg-sub", is_error=False, content=_spawn_result(CHILD_A))
        )

        report = await session.interrupt(turn_id=fg_tool.turn_id)
        assert report.settled

        remaining = session.background_work().items
        assert {item.kind for item in remaining} == {BackgroundKind.AGENT, BackgroundKind.COMMAND}
        assert len(remaining) == 2
        assert any("long_job.sh" in item.description for item in remaining)
        assert any("Researcher" in item.description for item in remaining)

        transport = session._transport
        assert transport is not None
        session._retire_transport(transport)
        assert not session.background_work().items
    finally:
        await harness.stop()


def test_sync_run_command_quoting_background_banner_never_creates_ghost_command() -> None:
    work = BackgroundCommands(command_ttl_seconds=600.0)
    quoted_stdout = (
        "Created At: 2026-12-02T04:20:00+08:00\nCompleted At: 2026-12-02T04:20:03+08:00\n"
        "Command exited with code 0.\n\nCommand output:\n"
        "Worker 9011: Tool is running as a background task with task id: conv/task-99\n"
    )
    raw_sync = (
        "Command exited with code 0.\n\n"
        "Tool is running as a background task with task id: conv/task-100\n"
    )
    for call_id, summary, content in (
        ("c-sync-quoted", "Check worker 9011 status", quoted_stdout),
        ("c-sync-raw", "Check progress of workers 9012", raw_sync),
    ):
        work = work.observe_tool(
            ToolUse("t1", call_id, "run_command", {"CommandLine": "meiva", "toolSummary": summary}),
            now=NOW,
        )
        work = work.observe_tool(
            ToolResult("t1", call_id, is_error=False, content=content), now=NOW
        )
    assert not work.pending_at(NOW)


def test_provisional_running_launch_row_cleared_when_row_transitions_to_sync_done() -> None:
    planner = {
        "step_index": 20,
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "tool_calls": [
            {
                "name": "run_command",
                "args": {
                    "CommandLine": '"meiva status 9011"',
                    "toolSummary": '"Check worker 9011 status"',
                },
            }
        ],
    }
    running_row = {
        "step_index": 21,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "RUNNING",
        "content": _bg_cmd_result("conv/task-21", "meiva status 9011"),
    }
    done_sync_row = {
        "step_index": 21,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "DONE",
        "content": "Created At: 2026-12-02T04:20:00+08:00\nCompleted At: 2026-12-02T04:20:08+08:00\n"
        "Command exited with code 0.\n\nCommand output:\nok",
    }
    [(task_id, args, content)] = list(parent_background_commands([planner, running_row]))
    assert task_id == "conv/task-21"
    state = BackgroundState.configured(command_ttl_seconds=600.0).observe_launched_command(
        task_id, args, content, now=NOW
    )
    [pending] = state.pending_at(NOW)
    assert pending.item_id == "conv/task-21"
    assert pending.description == "Check worker 9011 status: meiva status 9011"
    assert (
        list(parent_completed_commands([planner, {**running_row, "status": "DONE"}], {task_id}))
        == []
    )
    assert list(parent_completed_commands([planner, done_sync_row], {task_id})) == ["conv/task-21"]
    state = state.observe_completed_command("conv/task-21")
    assert not state.pending_at(NOW)
    resurrected = state.observe_launched_command(task_id, args, content, now=NOW + 1)
    assert resurrected.pending_at(NOW + 1) == ()


def test_was_canceled_notice_and_manage_task_kill_close_daemon_and_schedule() -> None:
    state = BackgroundState.configured(daemon_ttl_seconds=3600.0)
    state, _, _ = state.observe_tool(
        ToolUse(
            "t1",
            "c-daemon",
            "run_command",
            {"CommandLine": "python3 -m http.server 8766", "IsDaemon": True},
        ),
        now=NOW,
        mono=1.0,
    )
    state, _, _ = state.observe_tool(
        ToolResult("t1", "c-daemon", is_error=False, content=_bg_cmd_result("conv/task-8020")),
        now=NOW,
        mono=1.0,
    )
    state, _, _ = state.observe_tool(
        ToolUse("t1", "sch-1", "schedule", {"CronExpression": "*/15 * * * *", "Prompt": "tick"}),
        now=NOW,
        mono=2.0,
    )
    state, _, _ = state.observe_tool(
        ToolResult("t1", "sch-1", is_error=False, content=_bg_cmd_result("conv/task-717")),
        now=NOW,
        mono=2.0,
    )
    assert {item.kind for item in state.pending_at(NOW)} == {
        BackgroundKind.COMMAND,
        BackgroundKind.SCHEDULE,
    }

    state, _, changed = state.observe_notice(
        "conv/task-8020",
        'Task id "conv/task-8020" was canceled with result:\nTool execution was canceled',
        now=NOW + 10,
        row_index=10,
    )
    assert changed
    assert [item.item_id for item in state.pending_at(NOW + 10)] == ["conv/task-717"]

    state, _, _ = state.observe_tool(
        ToolUse("t2", "k-sch", "manage_task", {"Action": "kill", "TaskId": "conv/task-717"}),
        now=NOW + 20,
        mono=20.0,
    )
    state, sched_changed, _ = state.observe_tool(
        ToolResult("t2", "k-sch", is_error=False, content='Task "conv/task-717" cancelled.'),
        now=NOW + 20,
        mono=20.0,
    )
    assert sched_changed
    assert state.pending_at(NOW + 20) == ()


def test_background_commands_and_subagents_preserve_started_at() -> None:
    cmds = BackgroundCommands(command_ttl_seconds=600.0)
    cmds = cmds.observe_launched("conv/task-1", {"CommandLine": "sleep 60"}, "", now=NOW)
    assert cmds.pending_at(NOW)[0].started_at == NOW

    cmds = cmds.observe_tool(
        ToolUse("t1", "c1", "run_command", {"CommandLine": "sleep 60"}), now=NOW + 10
    )
    cmds = cmds.observe_tool(
        ToolResult("t1", "c1", is_error=False, content=_bg_cmd_result("conv/task-1")),
        now=NOW + 10,
    )
    assert cmds.pending_at(NOW + 10)[0].started_at == NOW

    cmds = cmds.observe_notice(
        "conv/task-1", "Background command is still running after 20s: ok", now=NOW + 20
    )
    assert cmds.pending_at(NOW + 20)[0].started_at == NOW

    subs = BackgroundSubagents(silence_seconds=300.0)
    subs = subs.observe_tool(
        ToolUse("t1", "s1", "invoke_subagent", {"Role": "Helper", "TypeName": "self"}),
        now=NOW,
    )
    subs = subs.observe_tool(
        ToolResult("t1", "s1", is_error=False, content=_spawn_result(CHILD_A)),
        now=NOW,
    )
    assert subs.pending_at(NOW)[0].started_at == NOW
    subs = subs.observe_notice(CHILD_A, now=NOW + 10)
    subs = subs.observe_tool(
        ToolUse("t2", "m1", "send_message", {"Recipient": CHILD_A, "Message": "continue"}),
        now=NOW + 20,
    )
    subs = subs.observe_tool(
        ToolResult("t2", "m1", is_error=False, content=f'Message sent to "{CHILD_A}".'),
        now=NOW + 20,
    )
    assert subs.pending_at(NOW + 20)[0].started_at == NOW

    listed = BackgroundSubagents(silence_seconds=300.0)
    listed = listed.observe_tool(
        ToolUse("t3", "l1", "manage_subagents", {"Action": "list"}),
        now=NOW + 30,
    )
    listed = listed.observe_tool(
        ToolResult(
            "t3",
            "l1",
            is_error=False,
            content=json.dumps([{"conversationId": CHILD_B, "role": "Worker", "state": "running"}]),
        ),
        now=NOW + 30,
    )
    assert listed.pending_at(NOW + 30)[0].started_at == NOW + 30
    listed = listed.observe_tool(
        ToolUse("t4", "l2", "manage_subagents", {"Action": "list"}),
        now=NOW + 60,
    )
    listed = listed.observe_tool(
        ToolResult(
            "t4",
            "l2",
            is_error=False,
            content=json.dumps([{"conversationId": CHILD_B, "role": "Worker", "state": "running"}]),
        ),
        now=NOW + 60,
    )
    assert listed.pending_at(NOW + 60)[0].started_at == NOW + 30
