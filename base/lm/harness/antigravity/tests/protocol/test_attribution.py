from __future__ import annotations

from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import (
    RecordChanged,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.antigravity.tests.support import seed_replay_history, start
from base.lm.harness.delivery import HarnessInput


async def test_load_sets_model_and_effort_before_prompt(tmp_path: Path) -> None:
    seed_replay_history(tmp_path)
    harness = await start(tmp_path, resume="conv-acp", extra_args=("--test-late-load-replay",))
    try:
        await harness.session.deliver([HarnessInput.of("new", "resumed")])
        completed = await harness.wait_for_type(TurnCompleted)
        assert "Fresh reply" in completed.text
        frames = harness.frames()
        assert [frame["method"] for frame in frames] == [
            "initialize",
            "session/load",
            "session/set_model",
            "session/prompt",
        ]
        assert frames[2]["params"] == {"sessionId": "conv-acp", "modelId": "gemini-4-hydrogen-low"}
    finally:
        await harness.stop()


@pytest.mark.parametrize("case", ["text", "tool"])
async def test_undrained_native_echo_keeps_the_same_process_for_the_followup(
    tmp_path: Path, case: str
) -> None:
    seed_replay_history(tmp_path)
    harness = await start(tmp_path, resume="conv-acp", extra_args=(f"--test-native-same-{case}",))
    try:
        await harness.session.deliver([HarnessInput.of("first", "unresolved-attribution")])
        first = await harness.wait_for_type(TurnCompleted)
        pid, generation = harness.session.cli_pid, harness.session.generation
        changes = sum(isinstance(e, RecordChanged) for e in harness.events)
        harness.release("delay-native-frame")
        harness.release("release-native")
        await harness.wait_for_marker("native-written")
        _ = await harness.wait_for(
            lambda _event: sum(isinstance(e, RecordChanged) for e in harness.events) > changes
        )

        followup = "same-text-without-planner" if case == "text" else "same-tool"
        await harness.session.deliver([HarnessInput.of("second", followup)])
        if case == "text":
            await harness.wait_for_marker("foreground-stop-read")
            harness.release("write-foreground")
        done = await harness.wait_for_type(
            TurnCompleted, lambda event: event.turn_id != first.turn_id
        )
        assert "OK" in done.text and pid is not None
        assert harness.session.cli_pid == pid and done.generation == generation
        assert sum(frame.get("method") == "session/load" for frame in harness.frames()) == 1
        if case == "tool":
            assert [
                (type(event), event.tool_use_id)
                for event in harness.events
                if isinstance(event, ToolUse | ToolResult) and event.turn_id == done.turn_id
            ] == [(ToolUse, "foreground-tool"), (ToolResult, "foreground-tool")]
    finally:
        await harness.stop()


@pytest.mark.parametrize("extra_args", [(), ("--test-native-child",)])
async def test_idle_native_record_changes_do_not_open_a_preview_turn(
    tmp_path: Path, extra_args: tuple[str, ...]
) -> None:
    harness = await start(tmp_path, extra_args=extra_args)
    try:
        await harness.session.deliver([HarnessInput.of("foreground", "native-HIDE")])
        _ = await harness.wait_for_type(TurnCompleted)
        changes = sum(isinstance(event, RecordChanged) for event in harness.events)
        harness.release()
        await harness.wait_for(
            lambda _event: sum(isinstance(e, RecordChanged) for e in harness.events) > changes
        )
        assert (
            harness.session.transcript().rows[-1]["content"] == "MEIVA_HIDE_FROM_USER\nTIMER_PURPLE"
        )
        assert [e.origin for e in harness.events if isinstance(e, TurnStarted)] == [
            TurnOrigin.INPUT
        ]
        assert len(harness.prompts()) == 1
    finally:
        await harness.stop()
