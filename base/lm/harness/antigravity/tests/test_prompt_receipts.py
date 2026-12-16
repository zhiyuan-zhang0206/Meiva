from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from base.lm.harness.antigravity.foreground import PromptTurn, PromptUsage, turn_usage
from base.lm.harness.antigravity.mapping import OutputProjection
from base.lm.harness.antigravity.session import ActiveTurn, AgySession
from base.lm.harness.antigravity.tests.support import make_session, sent_request, streaming_session
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot
from base.lm.harness.antigravity.transcript.window import EntryParser
from base.lm.harness.antigravity.transport import AgyTransport
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.events import TextDelta, TurnCompleted, Usage
from base.lm.harness.session.transcript.entries import AgentText, ToolCall, ToolResult
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records


@pytest.mark.parametrize(
    ("total", "expected_output"),
    [(52, 5), (54, 7), (None, 5), (999, 5), ("54", 5)],
)
def test_prompt_billing_uses_total_to_detect_separate_thoughts(
    total: int | str | None, expected_output: int
) -> None:
    result = {
        "inputTokens": 10,
        "cachedReadTokens": 30,
        "cachedWriteTokens": 7,
        "outputTokens": 5,
        "thoughtTokens": 2,
    }
    report = PromptUsage.from_result(result if total is None else {**result, "totalTokens": total})
    assert report is not None
    assert report.output == 5 and report.thought == 2
    assert report.billed() == Usage(47, expected_output, 7, 30)

    steps = (Usage(40, 5, 0, 30), Usage(20, 9))
    cancelled = turn_usage((report,), steps, request_count=2, terminal_reported=False)
    assert cancelled.usage == Usage(67, expected_output + 9, 7, 30) and cancelled.uncertain


@pytest.fixture
def orchestrator_rows() -> list[dict[str, object]]:
    """Load counters and row order from an agy 1.5.20 Carbon round trip."""
    fixture = Path(__file__).with_name("fixtures") / "orchestrator_round_trip.jsonl"
    return [json.loads(line) for line in fixture.read_text().splitlines()]


def test_orchestrator_round_trip_stays_in_one_prompt(
    orchestrator_rows: list[dict[str, object]],
) -> None:
    rows = orchestrator_rows
    key = "one"
    turn = PromptTurn(ActiveTurn(turn_id="turn", key=key, blocks=()), 0)
    turn.register_request(1, key)
    turn.stop_reason = "end_turn"
    receipt = PromptUsage.from_result(
        {
            "inputTokens": 35474,
            "cachedReadTokens": 28574,
            "outputTokens": 1564,
            "thoughtTokens": 1181,
            "totalTokens": 65612,
        }
    )
    assert receipt is not None
    turn.reports[1] = receipt
    projection = OutputProjection(0, keys=[key])
    projection.pending.append(
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "LANTERN"}}
    )
    turn.prove_projection(projection, rows)
    [reply] = projection.project(rows)
    assert reply.input_key == key and reply.notice is None
    assert turn.projection_ready(projection, rows)
    done = turn.complete(TranscriptSnapshot(rows, ()), "end_turn", "conv", 0.0, 1)
    assert done.text == "LANTERN" and done.usage == Usage(64_048, 1_564, 0, 28_574)
    assert done.num_turns == len(done.steps) == 4 and not done.usage_uncertain


def test_orchestrator_transcript_pairs_tools_across_handoffs(
    orchestrator_rows: list[dict[str, object]], loguru_records: LogRecords
) -> None:
    rows = orchestrator_rows
    entries = EntryParser(UnreadRows()).entries(
        [FileRow(offset=index, end=index + 1, row=row) for index, row in enumerate(rows)]
    )
    calls = [entry for entry in entries if isinstance(entry, ToolCall)]
    results = [entry for entry in entries if isinstance(entry, ToolResult)]
    assert [call.name for call in calls] == ["exit_plan_mode", "read_file", "enter_plan_mode"]
    assert [result.call_id for result in results] == [call.call_id for call in calls]
    assert [entry.text for entry in entries if isinstance(entry, AgentText)] == ["LANTERN"]
    assert not any(
        record["extra"].get("event") == "harness_record_row_unread" for record in loguru_records
    )


@pytest.mark.parametrize("scenario", ["unique", "duplicate", "overlap"])
def test_strict_owner_draft_requires_current_native_record(tmp_path: Path, scenario: str) -> None:
    session, turn, _emitted, record = streaming_session(tmp_path)
    turn.requires_output_attribution = True
    text = "MEIVA_DISPLAY_TO_USER\nVerified current reply."

    def take_deltas() -> list[TextDelta]:
        found: list[TextDelta] = []
        while not session._events.empty():
            if isinstance(event := session._events.get_nowait(), TextDelta):
                found.append(event)
        return found

    session._handle_update(
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
    )
    session._watch_output()
    assert not take_deltas()

    planner = {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "content": text,
        "input_tokens": 20,
        "output_tokens": 3,
    }
    rows = [planner]
    if scenario == "duplicate":
        rows.append(planner)
    if scenario == "overlap":
        rows.insert(
            0,
            {
                "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-11-22T19:38:44Z sender=conv/task-1 "
                "priority=MESSAGE_PRIORITY_HIGH content=timer",
            },
        )
        assert session._projection is not None
        session._projection.confirmed.add(2)
    with record.open("a") as stream:
        _ = stream.writelines(json.dumps(row) + "\n" for row in rows)
    session._watch_output()
    texts = take_deltas()
    assert [(event.text, event.reply_evidence) for event in texts] == [
        (text, "agy_foreground_record" if scenario == "unique" else None)
    ]
    assert texts[0].block is not None


def _attributed_subagent_session(tmp_path: Path, session_id: str) -> tuple[AgySession, Path]:
    base = make_session(tmp_path)
    config = replace(base.config, require_output_attribution=True)
    transport = AgyTransport(
        config,
        environ=base._environ or {},
        owner_uid=os.getuid(),
        generation_id="gen-subagent",
        clock=base._clock,
    )
    session = AgySession(
        config,
        environ=base._environ,
        binding=SessionBinding(),
        transport_factory=lambda: transport,
        clock=base._clock,
        home=base._home,
        timing_refresh_interval=0,
    )

    class _StubACP:
        pid: int | None = None
        alive: bool = False

        def next_request_id(self) -> int:
            return 1

        def prompt(self, _request: int, _blocks: object, *, before_write: object) -> None:
            assert callable(before_write)
            _ = before_write()

    transport.acp = _StubACP()  # type: ignore[assignment]
    session._session_id = session_id
    session._transport = transport
    assert session._home is not None
    record = (
        session._home
        / ".gemini/antigravity-cli/brain"
        / session_id
        / ".system_generated/logs/transcript_full.jsonl"
    )
    record.parent.mkdir(parents=True, exist_ok=True)
    record.touch()
    return session, record


async def test_fresh_attributed_session_subagent_yield_resume_preserves_display_reply(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    """Reproduce #2697 Turn 70: invoke_subagent yield + SYSTEM_MESSAGE resume on session/new."""
    session, record = _attributed_subagent_session(tmp_path, "conv-subagent")

    key = "k-subagent"
    ticket = ActiveTurn(
        turn_id="turn-70", key=key, blocks=HarnessInput.of(key, "delegate work").blocks
    )
    async with session._tasks:
        await session._begin(ticket)
        assert session._projection is not None and session._projection.fences_replay is True
        assert session._prompt_turn is not None and session._prompt_turn.requires_output_attribution

        yield_text = "MEIVA_HIDE_FROM_USER\nLaunching subagent and waiting for result."
        display_text = "MEIVA_DISPLAY_TO_USER\n" + " ".join(["Final reply body."] * 120)
        rows = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": sent_request(record, key, "delegate work"),
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [
                    {"id": "sub-1", "name": "invoke_subagent", "args": {"Role": "Worker"}}
                ],
                "input_tokens": 50,
                "output_tokens": 10,
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "content": 'Created the following subagent:\n{\n  "conversationId": "child-1"\n}',
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": yield_text,
                "input_tokens": 100,
                "output_tokens": 20,
            },
            {
                "step_index": 4,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": "[Message] timestamp=2026-12-16T03:00:00Z sender=child-1 "
                "priority=MESSAGE_PRIORITY_HIGH content=subagent finished",
            },
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": display_text,
                "input_tokens": 150,
                "output_tokens": 45,
            },
        ]
        with record.open("a", encoding="utf-8") as stream:
            _ = stream.writelines(json.dumps(row) + "\n" for row in rows)

        for chunk in (yield_text, display_text):
            session._handle_update(
                {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}}
            )
        # PromptUsage differs from step token sums (250 in / 65 out), mirroring ACP.
        session._handle_result(
            1,
            {
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 999, "outputTokens": 77, "totalTokens": 1076},
                }
            },
        )

    events: list[object] = []
    while not session._events.empty():
        events.append(session._events.get_nowait())
    completed = next(event for event in events if isinstance(event, TurnCompleted))
    assert display_text in completed.text
    assert yield_text in completed.text
    assert completed.record_projection is not None
    assert len(completed.record_projection.planner_rows) == 3
    assert not completed.usage_uncertain
    assert not any(
        entry["extra"].get("event") == "agy_acp_attribution_degraded" for entry in loguru_records
    )
