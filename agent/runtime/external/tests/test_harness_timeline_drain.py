from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest

from agent.ownership.tests.ownership_support import agent_row
from agent.runtime.external.harness_read_sink import END_WAIT_SECONDS, ReadTimelineSink
from agent.runtime.external.tests.harness_support import (
    FakeEngine,
    RuntimeFixture,
    completed,
    in_a_turn,
    insert_row,
    run_turn,
)
from agent.runtime.external.tests.harness_support import harness_runtime as harness_runtime
from base.agents.runtime_events.timing import TIMELINE_DRAIN_SECONDS
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.events.live.tests.live_capture import LiveEvents
from base.lm.harness import completed_turn
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources


def _append_jsonl(path: Path, rows: Sequence[dict[str, object]]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            _ = handle.write(json.dumps(row) + "\n")


async def test_finish_bounds_one_stalled_host_record_flush(
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    ctx = harness_runtime(FakeEngine(), agent_id=agent_id)
    publisher = ctx.event_publisher
    assert publisher is not None
    cancelled = asyncio.Event()

    async def stalled_flush() -> bool:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return False

    sink = ReadTimelineSink(
        replace(ctx, flush_external_timeline=stalled_flush),
        agent_id,
        publisher,
        non_human_wake=False,
        session_id=lambda: None,
    )
    async with asyncio.timeout(3):
        await sink.finish()
    assert cancelled.is_set()


@pytest.mark.parametrize("interrupted", [False, True])
async def test_antigravity_turn_end_does_not_wait_for_nonexistent_closing_row_or_time_out_drain(
    interrupted: bool,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    live_events: LiveEvents,
    loguru_records: LogRecords,
) -> None:
    agent_id = agent_row(db_conn)
    _ = insert_row(db_conn, agent_id, "chat", "user", "hello")
    sleeps: list[float] = []

    class RecordingTimers(ManualTimers):
        async def asleep(self, seconds: float) -> None:
            sleeps.append(seconds)

    engine = FakeEngine(
        script=lambda inputs: in_a_turn(
            [item.key for item in inputs],
            "MEIVA_DISPLAY_TO_USER\ndone",
            interrupted=interrupted,
        )
    )
    ctx = replace(harness_runtime(engine, agent_id=agent_id), event_publisher=live_events.publisher)
    clock = clock_over(RecordingTimers())
    sink = ReadTimelineSink(
        replace(ctx, clock_factory=lambda: clock),
        agent_id,
        live_events.publisher,
        non_human_wake=False,
        session_id=lambda: engine.session_id,
    )
    _ = await run_turn(ctx, agent_id, timeline=sink)

    assert sleeps == []
    assert loguru_records.extras(event="harness_live_timeline_failed") == []
    roles = [e.get("role") for e in await live_events.object_events()]
    assert ("cancelled" if interrupted else "llm_done") in roles


async def test_codex_finish_returns_immediately_when_flush_already_read_closing_row(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    agent_id = agent_row(db_conn)
    sid = f"codex-drain-{agent_id}"
    day = tmp_path / "codex/sessions/2026/12/03"
    day.mkdir(parents=True)
    rollout = day / f"rollout-2026-12-03T08-00-00-{sid}.jsonl"
    _append_jsonl(
        rollout,
        [
            {
                "timestamp": "2026-12-03T08:00:00Z",
                "ordinal": 0,
                "type": "session_meta",
                "payload": {"id": sid, "cwd": str(tmp_path)},
            },
            {
                "timestamp": "2026-12-03T08:00:01Z",
                "ordinal": 1,
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "old-turn"},
            },
        ],
    )

    sleeps: list[float] = []

    class RecordingTimers(ManualTimers):
        async def asleep(self, seconds: float) -> None:
            sleeps.append(seconds)
            self.advance(seconds)

    engine = FakeEngine()
    engine.session_id = sid
    base = harness_runtime(engine, agent_id=agent_id)
    clock = clock_over(RecordingTimers())
    ctx = replace(
        base,
        harness=Harness.CODEX,
        environ={"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "codex")},
        clock_factory=lambda: clock,
    )
    publisher = ctx.event_publisher
    assert publisher is not None
    sink = ReadTimelineSink(ctx, agent_id, publisher, non_human_wake=False, session_id=lambda: sid)

    await sink._read_logged()
    assert sink._closed_turns == 0

    _append_jsonl(
        rollout,
        [
            {
                "timestamp": "2026-12-03T08:00:05Z",
                "ordinal": 2,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "thread_id": sid,
                    "turn_id": "new-turn",
                    "started_at_ms": 1796284805000,
                    "completed_at_ms": 1796284805100,
                    "item": {
                        "type": "AgentMessage",
                        "id": "msg-new",
                        "phase": "final_answer",
                        "content": [{"type": "Text", "text": "MEIVA_DISPLAY_TO_USER\ndone"}],
                    },
                },
            },
            {
                "timestamp": "2026-12-03T08:00:06Z",
                "ordinal": 3,
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "new-turn"},
            },
        ],
    )
    await sink._read_logged()
    assert sink._closed_turns == 1

    turn = completed_turn(completed("new-turn", "MEIVA_DISPLAY_TO_USER\ndone"), "")
    await sink.finish((turn,))
    assert sleeps == []
    assert loguru_records.extras(event="harness_live_timeline_failed") == []


async def test_closing_row_poll_deadline_completes_within_drain_budget_without_warning(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    live_events: LiveEvents,
    loguru_records: LogRecords,
) -> None:
    assert END_WAIT_SECONDS < TIMELINE_DRAIN_SECONDS
    agent_id = agent_row(db_conn)
    _ = insert_row(db_conn, agent_id, "chat", "user", "hello")
    engine = FakeEngine(
        script=lambda inputs: in_a_turn(
            [item.key for item in inputs], "MEIVA_DISPLAY_TO_USER\ndone"
        )
    )
    base = harness_runtime(engine, agent_id=agent_id)
    sid = engine.session_id
    assert sid is not None
    day = tmp_path / "codex/sessions/2026/12/03"
    day.mkdir(parents=True)
    rollout = day / f"rollout-2026-12-03T08-00-00-{sid}.jsonl"
    _append_jsonl(
        rollout,
        [
            {
                "timestamp": "2026-12-03T08:00:00Z",
                "ordinal": 0,
                "type": "session_meta",
                "payload": {"id": sid, "cwd": str(tmp_path)},
            }
        ],
    )
    ctx = replace(
        base,
        harness=Harness.CODEX,
        environ={"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "codex")},
        event_publisher=live_events.publisher,
    )
    sink = ReadTimelineSink(
        ctx, agent_id, live_events.publisher, non_human_wake=False, session_id=lambda: sid
    )
    _ = await run_turn(ctx, agent_id, timeline=sink)

    assert loguru_records.extras(event="harness_live_timeline_failed") == []
    assert any(e.get("role") == "llm_done" for e in await live_events.object_events())
