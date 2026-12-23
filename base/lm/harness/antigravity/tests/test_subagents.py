from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest

from base.api_contracts.harness.arp.events import (
    AssistantText,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.lm.harness.antigravity.background import (
    BackgroundState,
    BackgroundSubagents,
    Schedules,
)
from base.lm.harness.antigravity.background.tracker import BackgroundTracker
from base.lm.harness.antigravity.rpc import extract_subagents_from_summaries
from base.lm.harness.antigravity.subagents import (
    Child,
    addressed_child,
    parent_spawns,
    parse_child,
)
from base.lm.harness.antigravity.tests.support import (
    Harness,
    start,
    trajectory_summary,
    write_summaries,
)
from base.lm.harness.antigravity.trajectory import (
    DescendantSnapshot,
    descendant_cascade_ids,
    direct_child_descendants,
)
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session import BackgroundItem, BackgroundKind

FIXTURE = Path(__file__).with_name("fixtures") / "subagent_conversation.json"
CONVERSATION = cast(dict[str, Any], json.loads(FIXTURE.read_text(encoding="utf-8")))
PARALLEL = cast(
    dict[str, Any],
    json.loads(FIXTURE.with_name("subagent_parallel.json").read_text(encoding="utf-8")),
)
CHILD = "child-conv"


def _record(home: Path, conversation_id: str) -> Path:
    return (
        home
        / ".gemini/antigravity-cli/brain"
        / conversation_id
        / ".system_generated/logs/transcript_full.jsonl"
    )


def _write_record(record: Path, rows: list[dict[str, Any]]) -> None:
    record.parent.mkdir(parents=True, exist_ok=True)
    _ = record.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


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


def test_a_descriptor_names_the_child_and_its_label() -> None:
    assert parse_child(CONVERSATION["parent_descriptor"]) == Child(CHILD, "Task Runner")
    assert parse_child({"conversationId": ""}) is None
    assert parse_child({"spawnStepIndex": 2}) is None
    assert parse_child([]) is None


def test_parallel_calls_each_get_their_own_arguments_and_output() -> None:
    events = list(parent_spawns(PARALLEL["parent_rows"], turn_id="turn-1"))
    assert [(call.tool_use_id, result.tool_use_id) for call, result in events] == [
        ("child-a", "child-a"),
        ("child-b", "child-b"),
    ]
    for (call, result), needle in zip(events, ("WORD-A", "WORD-B"), strict=True):
        assert call.name == "invoke_subagent" and needle in str(call.tool_input["Prompt"])
        assert f'"{call.tool_use_id}"' in result.content
        assert call.parent_tool_use_id is result.parent_tool_use_id is None


def test_a_spawn_whose_output_row_is_missing_is_not_found() -> None:
    [event] = list(parent_spawns(PARALLEL["parent_rows"][:3], turn_id="turn-1"))
    assert event[0].tool_use_id == "child-a"


def test_empty_recipient_cannot_be_an_addressed_child() -> None:
    assert (
        addressed_child(
            {"source": "MODEL", "status": "DONE", "content": 'Message sent to "".'},
            {"name": "send_message", "args": {"Recipient": ""}},
        )
        is None
    )


async def _parent_callback(harness: Harness, sender: str) -> tuple[TurnStarted, TurnCompleted]:
    wake = cast(
        TurnStarted,
        await harness.wait_for(
            lambda event: (
                isinstance(event, TurnStarted)
                and event.origin is TurnOrigin.HARNESS
                and event.detail == sender
            )
        ),
    )
    callback = cast(
        TurnCompleted,
        await harness.wait_for(
            lambda event: isinstance(event, TurnCompleted) and event.turn_id == wake.turn_id
        ),
    )
    return wake, callback


def _assert_parent_tools(harness: Harness, senders: tuple[str, ...]) -> None:
    calls = [event for event in harness.events if isinstance(event, ToolUse)]
    results = [event for event in harness.events if isinstance(event, ToolResult)]
    assert [(call.name, call.tool_use_id, call.parent_tool_use_id) for call in calls] == [
        ("invoke_subagent", sender, None) for sender in senders
    ]
    assert [(result.tool_use_id, result.parent_tool_use_id) for result in results] == [
        (sender, None) for sender in senders
    ]
    assert all(f'"{result.tool_use_id}"' in result.content for result in results)


def _assert_parent_callbacks(
    callbacks: list[tuple[TurnStarted, TurnCompleted]], senders: tuple[str, ...]
) -> None:
    assert [wake.detail for wake, _ in callbacks] == list(senders)
    assert len({wake.record_start for wake, _ in callbacks}) == len(senders)
    assert [reply.usage for _, reply in callbacks] == [
        Usage(267, 3, cache_read_input_tokens=30)
    ] * len(senders)
    assert [reply.text for _, reply in callbacks] == ["PARENT CALLBACK"] * len(senders)


@pytest.mark.parametrize(
    ("mode", "senders"),
    [("now", (CHILD,)), ("watch", (CHILD,)), ("parallel", ("child-a", "child-b"))],
    ids=["settlement", "watch", "parallel"],
)
async def test_a_turn_reports_its_spawn_and_real_callback_without_opening_child_record(
    tmp_path: Path, mode: str, senders: tuple[str, ...]
) -> None:
    child_paths = [_record(tmp_path / "home", sender) for sender in senders]
    for child in child_paths:
        _write_record(
            child,
            [
                *CONVERSATION["child_rows"],
                {"type": "PLANNER_RESPONSE", "content": "PRIVATE CHILD OUTPUT"},
            ],
        )
    with _open_spy(*child_paths) as opened:
        with child_paths[0].open("rb"):
            pass
        assert len(opened) == 1
        opened.clear()
        harness = await start(tmp_path)
        try:
            await harness.session.deliver([HarnessInput.of("delegate", f"delegate-{mode}")])
            if mode == "watch":
                _ = await harness.wait_for_type(ToolResult)
                assert not any(isinstance(event, TurnCompleted) for event in harness.events)
                harness.release("finish-delegate")
            completed = await harness.wait_for_type(TurnCompleted)
            assert completed.usage == Usage(40, 3, cache_read_input_tokens=30)
            assert completed.text == "OK"
            harness.release("return-to-parent")
            callbacks = [await _parent_callback(harness, sender) for sender in senders]
        finally:
            await harness.stop()
        _assert_parent_callbacks(callbacks, senders)
        _assert_parent_tools(harness, senders)
        assert "PRIVATE CHILD OUTPUT" not in repr(harness.events)
        assert opened == []


async def test_loading_parent_does_not_open_old_child_record_or_announce_its_spawn(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    parent = _record(home, "conv-acp")
    child = _record(home, CHILD)
    _write_record(parent, CONVERSATION["parent_rows"])
    _write_record(child, CONVERSATION["child_rows"])
    descriptors = parent.parent.parent / "subagents"
    descriptors.mkdir()
    _ = (descriptors / f"{CHILD}.json").write_text(json.dumps(CONVERSATION["parent_descriptor"]))
    with _open_spy(child) as opened:
        harness = await start(tmp_path, resume="conv-acp")
        try:
            await harness.session.deliver([HarnessInput.of("next", "next")])
            assert (await harness.wait_for_type(TurnCompleted)).text == "OK"
        finally:
            await harness.stop()
        assert not any(isinstance(event, ToolUse | ToolResult) for event in harness.events)
        assert opened == []


@pytest.mark.parametrize(
    "evidence", ["descriptor", "parent_result", "prior_turn_result", "notice_completion"]
)
async def test_watcher_retries_a_parent_notice_when_its_attribution_arrives_late(
    tmp_path: Path,
    evidence: str,
) -> None:
    harness = await start(tmp_path)
    session = harness.session
    child = _record(harness.home, CHILD)
    _write_record(child, CONVERSATION["child_rows"])
    parent = _record(harness.home, "conv-acp")
    planner, result = CONVERSATION["parent_rows"][1:3]
    notice = CONVERSATION["parent_rows"][4]
    unfinished = {**result, "status": "RUNNING"}
    running_notice = {**notice, "status": "RUNNING"}
    if evidence == "prior_turn_result":
        _write_record(parent, [planner, unfinished])
    elif evidence == "notice_completion":
        _write_record(parent, [planner, result])
    try:
        await session.deliver([HarnessInput.of("wait", "reactive")])
        reply = await harness.wait_for_type(AssistantText)
        turns = [reply.turn_id]
        turn, transport = session._prompt_turn, session._transport
        assert turn is not None and transport is not None
        session._track_schedule(
            ToolUse(
                turns[0], "timer", "schedule", {"DurationSeconds": 120, "TimerCondition": "any"}
            )
        )
        session._track_schedule(
            ToolResult(
                turns[0],
                "timer",
                False,
                "Tool is running as a background task with task id: conv-acp/task-10",
            )
        )
        floor = session.silence_floor_monotonic(turns)
        assert floor is not None
        added = [json.dumps(running_notice if evidence == "notice_completion" else notice)]
        if evidence == "parent_result":
            added[:0] = [json.dumps(planner), json.dumps(unfinished)]
        expected = len(session.transcript().rows) - turn.transcript_offset + len(added)
        with _open_spy(child) as opened:
            with parent.open("a") as handle:
                _ = handle.write("\n".join(added) + "\n")
            _ = await harness.wait_for(lambda _: turn.parent_rows_seen >= expected)
            assert session.silence_floor_monotonic(turns) == floor

            _finish_attribution(parent, evidence, (running_notice, notice), (unfinished, result))
            _ = await harness.wait_for(lambda _: session.silence_floor_monotonic(turns) is None)

            with parent.open("a") as handle:
                _ = handle.write('{"type":"CHECKPOINT","status":"DONE"}\n')
            _ = await harness.wait_for(lambda _: turn.parent_rows_seen >= expected + 1)
            assert opened == []
            if evidence in {"prior_turn_result", "notice_completion"}:
                assert turn.transcript_offset >= 2
                assert CHILD not in turn.announced_spawns
    finally:
        await harness.stop()


def _finish_attribution(
    parent: Path,
    evidence: str,
    notice_update: tuple[object, object],
    result_update: tuple[object, object],
) -> None:
    if evidence == "descriptor":
        descriptors = parent.parent.parent / "subagents"
        descriptors.mkdir()
        _ = (descriptors / f"{CHILD}.json").write_text(
            json.dumps(CONVERSATION["parent_descriptor"])
        )
    else:
        old, new = notice_update if evidence == "notice_completion" else result_update
        updated = parent.read_text().replace(json.dumps(old), json.dumps(new), 1)
        _ = parent.write_text(updated)


def test_direct_child_descendants_rolls_up_active_subtree_and_skips_killed() -> None:
    summaries: dict[str, object] = {
        "child-a": trajectory_summary("parent", running=False),
        "child-b": trajectory_summary("parent", running=True),
        "child-killed": trajectory_summary("parent", killed=True, running=True),
        "gc-1": trajectory_summary("child-a", running=True),
        "gc-2": {
            "status": "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS",
            "killed": False,
            "trajectoryMetadata": {"parentConversationId": "child-a"},
        },
        "gc-idle": trajectory_summary("child-a", running=False),
        "ggc-1": trajectory_summary("gc-idle", running=True),
        "gc-killed": trajectory_summary("child-a", killed=True, running=True),
        "ggc-under-killed": trajectory_summary("gc-killed", running=True),
        "gc-under-killed-direct": trajectory_summary("child-killed", running=True),
        "gc-b-idle": trajectory_summary("child-b", running=False),
    }
    snap = direct_child_descendants(summaries, "parent")
    # gc-idle is transitively active via ggc-1, so child-a has 4 active descendants:
    # gc-1, gc-2 (WAITING_FOR_DEPENDENTS), gc-idle, and ggc-1.
    assert snap.active_descendants == {"child-a": 4, "child-b": 0}
    assert snap.active_direct == frozenset({"child-b"})


def test_subagent_descendants_prevent_premature_clear_and_reconcile_lifecycle() -> None:
    now = 1_794_329_400.0
    spawn_json = json.dumps({"conversationId": CHILD, "subagentDescriptor": {"role": "Lead"}})
    work = BackgroundSubagents(silence_seconds=300.0)
    work = work.observe_tool(ToolUse("t1", "s1", "invoke_subagent", {"Role": "Lead"}), now=now)
    work = work.observe_tool(
        ToolResult(
            "t1", "s1", is_error=False, content=f"Created the following subagent:\n{spawn_json}"
        ),
        now=now,
    )

    work = work.reconcile_descendants({CHILD: 2}, (), now=now + 5)
    [item] = work.pending_at(now + 5)
    assert item.kind is BackgroundKind.AGENT
    assert item.item_id == CHILD
    assert item.active_workers_count == 2

    work = work.observe_notice(CHILD, now=now + 10)
    [still_active] = work.pending_at(now + 10)
    assert still_active.item_id == CHILD
    assert still_active.active_workers_count == 2

    work = work.reconcile_descendants({CHILD: 0}, {CHILD}, now=now + 20)
    [summarizing] = work.pending_at(now + 20)
    assert summarizing.active_workers_count == 0

    work = work.reconcile_descendants({CHILD: 0}, (), now=now + 25)
    assert not work.pending_at(now + 25)

    work = work.reconcile_descendants({CHILD: 1}, (), now=now + 30)
    [recovered] = work.pending_at(now + 30)
    assert recovered.item_id == CHILD
    assert recovered.active_workers_count == 1

    work = work.observe_tool(
        ToolUse("t2", "k1", "manage_subagents", {"Action": "kill", "ConversationIds": [CHILD]}),
        now=now + 35,
    )
    work = work.observe_tool(ToolResult("t2", "k1", is_error=False, content="Killed"), now=now + 35)
    work = work.reconcile_descendants({CHILD: 3}, {CHILD}, now=now + 40)
    assert not work.pending_at(now + 40)


async def _wait_for_background(
    harness: Harness,
    predicate: Callable[[tuple[BackgroundItem, ...]], bool],
) -> tuple[BackgroundItem, ...]:
    async with asyncio.timeout(5):
        while True:
            items = harness.session.background_work().items
            if predicate(items):
                return items
            await asyncio.sleep(0.01)


async def test_session_rolls_up_grandchildren_without_flattening_or_opening_transcripts(
    tmp_path: Path,
) -> None:
    class _Timers(ManualTimers):
        async def asleep(self, seconds: float) -> None:
            await asyncio.sleep(seconds)

    timers = _Timers()
    write_summaries(
        tmp_path,
        {
            CHILD: trajectory_summary("conv-acp", running=True),
            "gc-1": trajectory_summary(CHILD, running=True),
            "gc-2": trajectory_summary(CHILD, running=True),
            "gc-killed": trajectory_summary(CHILD, killed=True, running=True),
        },
    )
    harness = await start(tmp_path, clock=clock_over(timers))
    child_record = _record(harness.home, CHILD)
    gc_record = _record(harness.home, "gc-1")
    for path in (child_record, gc_record):
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text('{"type":"PLANNER_RESPONSE","content":"PRIVATE"}\n', encoding="utf-8")
    try:
        with _open_spy(child_record, gc_record) as opened:
            await harness.session.deliver([HarnessInput.of("delegate", "delegate-now")])
            _ = await harness.wait_for_type(TurnCompleted)

            [direct] = await _wait_for_background(
                harness, lambda items: len(items) == 1 and items[0].active_workers_count == 2
            )
            assert direct.kind is BackgroundKind.AGENT
            assert direct.item_id == CHILD
            assert direct.active_workers_count == 2

            write_summaries(
                tmp_path,
                {
                    CHILD: trajectory_summary("conv-acp", running=False),
                    "gc-1": trajectory_summary(CHILD, running=True),
                    "gc-2": trajectory_summary(CHILD, running=True),
                },
            )
            harness.release("return-to-parent")
            wake = cast(
                TurnStarted,
                await harness.wait_for(
                    lambda e: (
                        isinstance(e, TurnStarted)
                        and e.origin is TurnOrigin.HARNESS
                        and e.detail == CHILD
                    )
                ),
            )
            _ = await harness.wait_for(
                lambda e: isinstance(e, TurnCompleted) and e.turn_id == wake.turn_id
            )
            [held] = harness.session.background_work().items
            assert held.item_id == CHILD
            assert held.active_workers_count == 2

            write_summaries(
                tmp_path,
                {
                    CHILD: trajectory_summary("conv-acp", running=False),
                    "gc-1": trajectory_summary(CHILD, running=False),
                    "gc-2": trajectory_summary(CHILD, running=False),
                },
            )
            timers.advance(5.0)
            _ = await _wait_for_background(harness, lambda items: not items)
            assert opened == []
    finally:
        await harness.stop()


def _cyclic_liveness_summaries() -> dict[str, object]:
    return {
        "c-run": trajectory_summary("parent", running=True),
        "c-step": trajectory_summary("parent", running=False),
        "c-sched": trajectory_summary("parent", running=False),
        "c-bg": trajectory_summary("parent", running=False),
        "c-wait-empty": {
            "status": "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS",
            "killed": False,
            "trajectoryMetadata": {"parentConversationId": "parent"},
        },
        "c-wait-parent": {
            "status": "CASCADE_RUN_STATUS_WAITING_FOR_DEPENDENTS",
            "killed": False,
            "trajectoryMetadata": {"parentConversationId": "parent"},
        },
        "gc-under-wait": trajectory_summary("c-wait-parent", running=False),
        "c-idle": trajectory_summary("parent", running=False),
        "c-killed": trajectory_summary("parent", killed=True, running=True),
        "gc-killed": trajectory_summary("c-killed", running=True),
        "c-cycle-a": trajectory_summary("parent", running=False),
        "c-cycle-b": trajectory_summary("c-cycle-a", running=False),
        "parent": trajectory_summary("c-cycle-b", running=True),
    }


def test_descendant_cascade_ids_handles_cycles_and_skips_killed() -> None:
    summaries = _cyclic_liveness_summaries()
    descendants = descendant_cascade_ids(summaries, "parent")
    assert "parent" not in descendants
    assert "c-killed" not in descendants
    assert "gc-killed" not in descendants
    assert {"c-run", "c-step", "c-sched", "c-bg", "gc-under-wait", "c-cycle-b"} <= set(descendants)


def test_liveness_graph_distinguishes_direct_axes() -> None:
    summaries = _cyclic_liveness_summaries()
    graph = DescendantSnapshot.liveness_graph(
        summaries,
        "parent",
        extra_working={"c-step"},
        extra_schedules={"c-sched", "gc-under-wait"},
        extra_backgrounds={"c-bg"},
    )
    expected = {
        "c-run": (True, True, 0),
        "c-step": (True, True, 0),
        "c-sched": (False, True, 0),
        "c-bg": (False, True, 0),
        "c-wait-empty": (False, True, 0),
        "c-wait-parent": (False, True, 1),
        "c-idle": (False, False, 0),
    }
    assert {
        key: (graph[key].working, graph[key].active, graph[key].active_descendants_count)
        for key in expected
    } == expected


def test_extract_subagents_distinguishes_direct_axes() -> None:
    summaries = _cyclic_liveness_summaries()
    subs = {
        sub.external_id: sub
        for sub in extract_subagents_from_summaries(
            summaries,
            "parent",
            extra_working={"c-step"},
            extra_schedules={"c-sched", "gc-under-wait"},
            extra_backgrounds={"c-bg"},
        )
    }
    # Active grandchild explains c-wait-parent; no spurious has_live_background flag.
    expected = {
        "c-run": (True, False, False, 0, 0),
        "c-step": (True, False, False, 0, 0),
        "c-sched": (False, True, False, 0, 0),
        "c-bg": (False, False, True, 0, 0),
        "c-wait-empty": (False, False, True, 0, 0),
        "c-wait-parent": (False, False, False, 1, 1),
    }
    assert {
        cid: (
            sub.working,
            sub.has_live_schedule,
            sub.has_live_background,
            sub.active_descendants_count,
            sub.active_workers_count,
        )
        for cid, sub in subs.items()
    } == expected


def test_background_subagents_reconcile_snapshot_flags() -> None:
    now = 1_794_329_400.0
    summaries: dict[str, object] = {
        "c-run": trajectory_summary("parent", running=True),
        "c-sched": trajectory_summary("parent", running=False),
        "c-bg": trajectory_summary("parent", running=False),
        "c-parent": trajectory_summary("parent", running=False),
        "gc-live": trajectory_summary("c-parent", running=True),
    }
    snap = direct_child_descendants(
        summaries,
        "parent",
        extra_schedules={"c-sched"},
        extra_backgrounds={"c-bg"},
    )
    work = BackgroundSubagents(silence_seconds=300.0).reconcile_descendants(snap, now=now)
    by_id = {item.item_id: item for item in work.pending_at(now)}
    assert set(by_id) == {"c-run", "c-sched", "c-bg", "c-parent"}
    assert by_id["c-run"].working is True
    assert by_id["c-sched"].working is False and by_id["c-sched"].has_live_schedule is True
    assert by_id["c-bg"].working is False and by_id["c-bg"].has_live_background is True
    assert by_id["c-parent"].working is False
    assert by_id["c-parent"].active_descendants_count == 1
    assert by_id["c-parent"].active_workers_count == 1


async def test_tracker_keeps_refreshing_after_children_clear_and_catches_spontaneous_wake() -> None:
    from base.clock import Clock, ClockConfig

    timers = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=timers, now=timers.now)
    tasks: list[asyncio.Task[None]] = []
    fetches = 0
    snapshot = DescendantSnapshot(active_descendants={}, active_direct=frozenset())

    async def fake_fetch(_force_fresh: bool) -> DescendantSnapshot:
        nonlocal fetches
        fetches += 1
        return snapshot

    tracker = BackgroundTracker(
        BackgroundState.configured(subagent_silence_seconds=300.0),
        clock=clock,
        child_label=lambda cid: f"Role-{cid}",
        spawn=lambda coro: (t := asyncio.create_task(coro), tasks.append(t), t)[2],
        fetch_descendants=fake_fetch,
        descendant_refresh_interval=5.0,
    )

    _ = tracker.tick(foreground_active=False)
    _ = await asyncio.gather(*tasks)
    tasks.clear()
    assert fetches == 1
    assert tracker.pending() == ()

    # After interval passes with zero tracked children, tracker keeps polling and picks up
    # a spontaneously woken descendant with accurate direct liveness flags.
    snapshot = DescendantSnapshot(
        active_descendants={"woken": 0},
        active_direct=frozenset({"woken"}),
        schedule_direct=frozenset({"woken"}),
    )
    timers.advance(10.0)
    _ = tracker.tick(foreground_active=False)
    _ = await asyncio.gather(*tasks)
    tasks.clear()
    assert fetches == 2
    [item] = tracker.pending()
    assert item.item_id == "woken"
    assert item.working is False
    assert item.has_live_schedule is True
    assert item.active_descendants_count == 0


def test_schedules_kill_removes_detached_timer_and_reply_finished_clears_armed_timer() -> None:
    sched = Schedules()
    sched = sched.observe_tool(
        ToolUse("t1", "u1", "schedule", {"DurationSeconds": 120, "Prompt": "wake me"}),
        now=100.0,
        mono=100.0,
    )
    sched = sched.observe_tool(
        ToolResult(
            "t1",
            "u1",
            is_error=False,
            content="Tool is running as a background task with task id: conv/task-1",
        ),
        now=101.0,
        mono=101.0,
    )
    assert sched.timers
    armed_cleared = sched.reply_finished("conv/task-1", "wake me", now=102.0)
    assert not armed_cleared.timers

    detached = sched.finish_turn("t1", now=102.0, monotonic_now=102.0, cancelled=False)
    assert len(detached.pending_at(103.0)) == 1
    killed = detached.observe_tool(
        ToolUse("t2", "k1", "manage_task", {"Action": "kill", "TaskId": "conv/task-1"}),
        now=104.0,
        mono=104.0,
    )
    killed = killed.observe_tool(
        ToolResult("t2", "k1", is_error=False, content='Task "conv/task-1" cancelled.'),
        now=104.0,
        mono=104.0,
    )
    assert not killed.pending_at(105.0)
