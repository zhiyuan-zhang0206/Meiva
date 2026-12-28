# meiva:note
# How a Meiva Harness session takes the standing context MMHR writes: it reports whether a resumed
# window still holds it, and a window compacted inside a turn waits for it before the next model
# call. The Host's half is `base`'s delivery record; here it is a script answering events.
# meiva:link meiva_harness/agent/graph/docs/context-notes/context-notes.md
from __future__ import annotations

import asyncio
import io
import random
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.commands import HarnessInput, SteerCommand, TextBlock
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    CompactionFailed,
    ContextCompacted,
    ContextUsage,
    InputInContext,
    InputLost,
    SessionStarted,
    TurnCompleted,
)
from base.api_contracts.harness.arp.jsonl import (
    ArpCommand,
    CompactFrame,
    InterruptFrame,
    MeivaPrompt,
    dump_command,
    parse_event,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec
from base.api_contracts.harness.values import OpenQuestion, QuestionType, TextQuestion
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.lm.system_note import context_window_note, wrap_system_note
from meiva_harness.agent.graph.hooks.compact import COMPACTION_INSTRUCTION
from meiva_harness.process import STANDING_CONTEXT_WAIT_S, run_harness
from meiva_harness.tests.fake_model import (
    ScriptedHarnessModel,
    make_auto_compacted_model,
    make_model,
)
from meiva_harness.tests.spec_fixture import MODEL, make_launch_spec

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_CHAT = "c" * 64
_NOTE = "n" * 64
_STANDING = context_window_note("Shared index fixture")
_AGAIN = context_window_note("Shared index fixture, again")

type Answer = Callable[[ArpEvent], Sequence[ArpCommand]]


class _Host(io.BytesIO):
    """The Host end of the pipe: answers each event at once and closes after `turns` of them."""

    def __init__(self, answer: Answer, *, ends_with: type[ArpEvent] = TurnCompleted) -> None:
        super().__init__()
        self.reader = asyncio.StreamReader()
        self.events: list[ArpEvent] = []
        self._answer = answer
        self._ends_with = ends_with

    def write(self, buffer: object) -> int:
        assert isinstance(buffer, bytes)
        event = parse_event(buffer)
        self.events.append(event)
        for command in self._answer(event):
            self.reader.feed_data(dump_command(command))
        if isinstance(event, self._ends_with):
            self.reader.feed_eof()
        return len(buffer)

    def seen[T](self, kind: type[T]) -> list[T]:
        return [event for event in self.events if isinstance(event, kind)]


def _chat(
    text: str = "hello harness", *, lead: str = "", key: str = _CHAT, inbox_id: int = 1
) -> HarnessInput:
    prompt = MeivaPrompt(inbox_id=inbox_id, text=text, source="user", claimed_at=_NOW)
    return HarnessInput(key, (TextBlock(lead),) if lead else (), prompt=prompt)


def _steer(entry: HarnessInput) -> SteerCommand:
    return SteerCommand(input=entry, turn_id=_CHAT, generation=1)


async def _serve(
    spec: HarnessLaunchSpec,
    model: ScriptedHarnessModel,
    host: _Host,
    *,
    context_wait_s: float = STANDING_CONTEXT_WAIT_S,
) -> _Host:
    async with asyncio.timeout(60):
        code = await run_harness(
            spec,
            executable=Path(sys.executable),
            clock=Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS),
            rng=random.Random(),  # noqa: S311
            reader=host.reader,
            output=host,
            context_wait_s=context_wait_s,
            bind_model=lambda _spec, _slices, _catalog: model,
        )
    assert code == 0, host.events[-1]
    return host


def _script(*answers: tuple[type[ArpEvent], ArpCommand]) -> Answer:
    """Send each command the first time its event arrives."""
    left = list(answers)

    def answer(event: ArpEvent) -> Sequence[ArpCommand]:
        now = [command for kind, command in left if isinstance(event, kind)]
        left[:] = [item for item in left if not isinstance(event, item[0])]
        return now

    return answer


def _compacting_model() -> ScriptedHarnessModel:
    """A model whose first step already fills the window."""
    model = make_auto_compacted_model(MODEL)
    model.responses = model.responses[1:]
    return model


def _holds(model: ScriptedHarnessModel, call: int, text: str) -> int:
    return sum(message.text.count(text) for message in model.requests[call])


@pytest.mark.parametrize(
    "standing",
    [
        _STANDING,
        # What a session that an earlier version opened keeps in its checkpoint.
        wrap_system_note("Standing context from Meiva Meta-Harness (MMH):\n\nShared index fixture"),
        wrap_system_note("Notice from MMH (turn guidance):\n\nShared index fixture"),
        wrap_system_note("Notice from MMH (context window 1)\n\nShared index fixture"),
    ],
)
async def test_a_session_reports_whether_its_window_still_holds_the_standing_context(
    tmp_path: Path, standing: str
) -> None:
    spec = make_launch_spec(tmp_path)
    compact = CompactFrame(command_id=1, claimed_at=_NOW, open_questions=())

    first = await _serve(
        spec, make_model(MODEL), _Host(_script((SessionStarted, _chat(lead=standing))))
    )
    summary = make_model(MODEL)
    summary.responses = [summary.responses[0].model_copy(update={"content": "summary " * 200})]
    second = await _serve(
        spec, summary, _Host(_script((SessionStarted, compact)), ends_with=ContextCompacted)
    )
    assert [event.command_id for event in second.seen(ContextCompacted)] == [1]
    third = await _serve(spec, make_model(MODEL), _Host(_script((SessionStarted, _chat()))))

    reported = [host.seen(SessionStarted)[0].standing_context for host in (first, second, third)]
    assert reported == [False, True, False]


_SUMMARY = "what was done so far " * 20
_COMPACT = CompactFrame(
    command_id=1,
    claimed_at=_NOW,
    open_questions=(
        OpenQuestion(
            id=7,
            title="Which database?",
            content=None,
            question=TextQuestion(type=QuestionType.TEXT),
        ),
    ),
)


# meiva:note
# Nobody waits for an answer to a compact command, so the model writes the summary and is not asked
# again. The next message opens the new window: the summary, the open questions, what MMHR says, then
# the message.
async def test_a_compact_command_asks_the_model_for_the_summary_only(tmp_path: Path) -> None:
    spec = make_launch_spec(tmp_path)
    opening = _script((SessionStarted, _chat(lead=_STANDING)))
    _ = await _serve(spec, make_model(MODEL), _Host(opening))
    model = make_model(MODEL)
    model.responses = [model.responses[0].model_copy(update={"content": _SUMMARY})]
    host = await _serve(
        spec, model, _Host(_script((SessionStarted, _COMPACT)), ends_with=ContextCompacted)
    )

    [summary_request] = model.requests
    assert COMPACTION_INSTRUCTION in summary_request[-1].text
    [usage] = host.seen(ContextUsage)
    assert usage.used_tokens > 0

    after = make_model(MODEL)
    follow_up = "f" * 64
    _ = await _serve(
        spec,
        after,
        _Host(_script((SessionStarted, _chat("go on", lead=_AGAIN, key=follow_up, inbox_id=2)))),
    )
    [request] = after.requests
    texts = [message.text for message in request]
    order = [
        next(i for i, text in enumerate(texts) if part in text)
        for part in (_SUMMARY.strip(), "Which database?", _AGAIN, "go on")
    ]
    assert order == sorted(order)
    assert _holds(after, 0, _STANDING) == 0


async def test_a_compact_command_with_nothing_to_compact_asks_the_model_nothing(
    tmp_path: Path,
) -> None:
    model = make_model(MODEL)
    host = await _serve(
        make_launch_spec(tmp_path),
        model,
        _Host(_script((SessionStarted, _COMPACT)), ends_with=CompactionFailed),
    )
    assert model.requests == []
    [failure] = host.seen(CompactionFailed)
    assert failure.error == "There is no conversation to compact yet."
    assert host.seen(ContextCompacted) == []


async def test_a_lead_is_read_before_the_message_and_is_not_an_input_of_its_own(
    tmp_path: Path,
) -> None:
    model = make_model(MODEL)
    host = await _serve(
        make_launch_spec(tmp_path),
        model,
        _Host(_script((SessionStarted, _chat(lead=_STANDING)))),
    )
    texts = [message.text for message in model.requests[0]]
    assert texts[-2] == _STANDING
    assert texts[-1].endswith("hello harness")
    [turn] = host.seen(TurnCompleted)
    assert turn.committed is not None
    assert [item.input_key for item in turn.committed.inputs] == [_CHAT]


async def test_a_window_compacted_in_a_turn_gets_its_context_before_the_next_model_call(
    tmp_path: Path,
) -> None:
    model = _compacting_model()
    host = await _serve(
        make_launch_spec(tmp_path),
        model,
        _Host(
            _script(
                (SessionStarted, _chat(lead=_STANDING)),
                (ContextCompacted, _steer(HarnessInput.of(_NOTE, _AGAIN))),
            )
        ),
    )
    assert _holds(model, -1, _STANDING) == 0
    assert _holds(model, -1, _AGAIN) == 1
    assert [event.key for event in host.seen(InputInContext)] == [_CHAT, _NOTE]
    assert host.seen(InputLost) == []
    [turn] = host.seen(TurnCompleted)
    assert turn.committed is not None
    assert [item.input_key for item in turn.committed.inputs] == [_CHAT]


async def test_a_host_that_does_not_answer_a_compaction_costs_only_the_wait(
    tmp_path: Path,
) -> None:
    model = _compacting_model()
    host = await _serve(
        make_launch_spec(tmp_path),
        model,
        _Host(_script((SessionStarted, _chat(lead=_STANDING)))),
        context_wait_s=0.05,
    )
    [turn] = host.seen(TurnCompleted)
    assert not turn.interrupted
    assert "standing=False" in turn.text


async def test_a_message_that_arrives_during_the_wait_does_not_end_it(tmp_path: Path) -> None:
    follow_up = "f" * 64
    model = _compacting_model()
    host = await _serve(
        make_launch_spec(tmp_path),
        model,
        _Host(
            _script(
                (SessionStarted, _chat(lead=_STANDING)),
                (ContextCompacted, _steer(_chat("one more thing", key=follow_up, inbox_id=2))),
                (ContextCompacted, _steer(HarnessInput.of(_NOTE, _AGAIN))),
            )
        ),
    )
    texts = [message.text for message in model.requests[-1]]
    assert texts[-2] == _AGAIN
    assert texts[-1].endswith("one more thing")
    assert len(host.seen(TurnCompleted)) == 1


async def test_an_interrupt_ends_the_wait(tmp_path: Path) -> None:
    model = _compacting_model()
    host = await _serve(
        make_launch_spec(tmp_path),
        model,
        _Host(
            _script(
                (SessionStarted, _chat(lead=_STANDING)),
                (ContextCompacted, InterruptFrame(turn_id=_CHAT)),
            )
        ),
        context_wait_s=3600,
    )
    [turn] = host.seen(TurnCompleted)
    assert turn.interrupted


async def test_a_note_alone_does_not_continue_a_finished_turn(tmp_path: Path) -> None:
    model = make_model(MODEL)
    host = await _serve(
        make_launch_spec(tmp_path),
        model,
        _Host(
            _script(
                (SessionStarted, _chat(lead=_STANDING)),
                (InputInContext, _steer(HarnessInput.of(_NOTE, _AGAIN))),
            )
        ),
    )
    assert len(model.requests) == 1
    assert [event.key for event in host.seen(InputLost)] == [_NOTE]
    assert len(host.seen(TurnCompleted)) == 1
