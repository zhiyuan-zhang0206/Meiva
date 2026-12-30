from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import (
    ToolResult,
    ToolUse,
    TurnCompleted,
)
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import extract_subagents_from_summaries
from base.lm.harness.antigravity.subagents import (
    Child,
    parse_child,
)
from base.lm.harness.antigravity.tests.support import (
    Harness,
    start,
    trajectory_summary,
    write_summaries,
)
from base.lm.harness.antigravity.trajectory import (
    descendant_cascade_ids,
)
from base.lm.harness.antigravity.transcript.window import EntryParser
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session import BackgroundItem, BackgroundKind
from base.lm.harness.session.transcript.entries import ToolCall
from base.lm.harness.session.transcript.entries import ToolResult as RecordedResult
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "subagent_conversation.json"


def _load_object(path: Path) -> dict[str, object]:
    parsed = object_of(json.loads, path.read_text(encoding="utf-8"))
    assert is_object_dict(parsed)
    return parsed


def _fixture_dict(data: Mapping[str, object], key: str) -> dict[str, object]:
    value = data[key]
    assert is_object_dict(value)
    return value


def _fixture_rows(data: Mapping[str, object], key: str) -> list[dict[str, object]]:
    value = data[key]
    assert is_object_list(value)
    rows: list[dict[str, object]] = []
    for item in value:
        assert is_object_dict(item)
        rows.append(item)
    return rows


CONVERSATION = _load_object(FIXTURE)
PARALLEL = _load_object(FIXTURE.with_name("subagent_parallel.json"))
CHILD = "child-conv"


def _record(home: Path, conversation_id: str) -> Path:
    return (
        home
        / ".gemini/antigravity-cli/brain"
        / conversation_id
        / ".system_generated/logs/transcript_full.jsonl"
    )


def _write_record(record: Path, rows: Sequence[Mapping[str, object]]) -> None:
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
    assert parse_child(_fixture_dict(CONVERSATION, "parent_descriptor")) == Child(
        CHILD, "Task Runner"
    )
    assert parse_child({"conversationId": ""}) is None
    assert parse_child({"spawnStepIndex": 2}) is None
    assert parse_child([]) is None


@pytest.mark.parametrize(
    ("row_count", "children"), [(3, ("child-a",)), (5, ("child-a", "child-b"))]
)
def test_parallel_parent_record_pairs_each_result_with_its_call(
    row_count: int, children: tuple[str, ...]
) -> None:
    rows = _fixture_rows(PARALLEL, "parent_rows")[:row_count]
    entries = EntryParser(UnreadRows()).entries(
        [FileRow(offset=index, end=index + 1, row=row) for index, row in enumerate(rows)]
    )
    calls = [entry for entry in entries if isinstance(entry, ToolCall)]
    results = [entry for entry in entries if isinstance(entry, RecordedResult)]
    assert [call.name for call in calls] == ["invoke_subagent", "invoke_subagent"]
    assert [call.tool_input["Role"] for call in calls] == ["Worker A", "Worker B"]
    assert [result.call_id for result in results] == [
        call.call_id for call in calls[: len(children)]
    ]
    assert all(
        f'"{child}"' in result.content for child, result in zip(children, results, strict=True)
    )


async def test_loading_parent_does_not_open_old_child_record_or_announce_its_spawn(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    parent = _record(home, "conv-acp")
    child = _record(home, CHILD)
    _write_record(parent, _fixture_rows(CONVERSATION, "parent_rows"))
    _write_record(child, _fixture_rows(CONVERSATION, "child_rows"))
    descriptors = parent.parent.parent / "subagents"
    descriptors.mkdir()
    _ = (descriptors / f"{CHILD}.json").write_text(
        json.dumps(_fixture_dict(CONVERSATION, "parent_descriptor"))
    )
    with _open_spy(child) as opened:
        harness = await start(tmp_path, resume="conv-acp")
        try:
            await harness.session.deliver([HarnessInput.of("next", "next")])
            assert (await harness.wait_for_type(TurnCompleted)).text == "OK"
        finally:
            await harness.stop()
        assert not any(isinstance(event, ToolUse | ToolResult) for event in harness.events)
        assert opened == []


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
            "conv-acp": {"status": "CASCADE_RUN_STATUS_IDLE"},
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

            direct, *below = await _wait_for_background(harness, lambda items: len(items) == 3)
            assert direct.kind is BackgroundKind.AGENT
            assert direct.item_id == CHILD
            assert {(one.item_id, one.parent_id) for one in below} == {
                ("gc-1", CHILD),
                ("gc-2", CHILD),
            }

            write_summaries(
                tmp_path,
                {
                    "conv-acp": {"status": "CASCADE_RUN_STATUS_IDLE"},
                    CHILD: trajectory_summary("conv-acp", running=False),
                    "gc-1": trajectory_summary(CHILD, running=True),
                    "gc-2": trajectory_summary(CHILD, running=True),
                },
            )
            harness.release("return-to-parent")
            await harness.wait_for(
                lambda _event: (
                    harness.session.transcript().rows[-1].get("content") == "PARENT CALLBACK"
                )
            )
            held = harness.session.background_work().items
            assert [one.item_id for one in held] == [CHILD, "gc-1", "gc-2"]

            write_summaries(
                tmp_path,
                {
                    "conv-acp": {"status": "CASCADE_RUN_STATUS_IDLE"},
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
        "c-run": (None, True, False, False),
        "c-step": (None, True, False, False),
        "c-sched": (None, False, True, False),
        "c-bg": (None, False, False, True),
        "c-wait-empty": (None, False, False, True),
        "c-wait-parent": (None, False, False, True),
        "gc-under-wait": ("c-wait-parent", False, True, False),
    }
    assert {
        cid: (sub.parent_id, sub.working, sub.has_live_schedule, sub.has_live_background)
        for cid, sub in subs.items()
    } == expected
