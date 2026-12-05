from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.tests.fake_sdk import FakeSDK, ResultMessage, SystemMessage, UserMessage
from base.lm.harness.claude.tests.support import Harness, replay, start
from base.lm.harness.delivery import HarnessInput, ImageBlock, TextBlock
from base.lm.harness.delivery.tests.sent import send
from base.lm.harness.events import (
    AckSignal,
    AssistantText,
    HarnessCause,
    InputInContext,
    InputReceived,
    InterruptConfirmed,
    SessionFailed,
    SessionStarted,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records


async def seen(harness: Harness, kind: type) -> list[Any]:
    await asyncio.sleep(0.01)
    return harness.of(kind)


async def first_turn(harness: Harness) -> Any:
    ticket = await send(harness, "one", key="first")
    await asyncio.sleep(0.01)
    return ticket


async def test_a_recorded_idle_input_opens_before_its_stream_echo(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    path = tmp_path / ".claude" / "projects" / "workspace" / "session-1.jsonl"
    path.parent.mkdir(parents=True)
    wire_id = key_uuid("fresh")
    user_row = {"type": "user", "sessionId": "session-1", "uuid": wire_id}
    path.write_text(json.dumps(user_row) + "\n")
    harness = await start(tmp_path, passive=True, environ={"HOME": str(tmp_path)})
    try:
        await harness.wait_for(lambda event: isinstance(event, SessionStarted))
        await harness.session.deliver([HarnessInput.of("fresh", "fresh input")])

        with path.open("a") as record:
            record.write('{"type":"queue-operation","operation":"enqueue"}\n')
            record.write(json.dumps({**user_row, "isSidechain": True}) + "\n")
            record.write(json.dumps(user_row))
        await asyncio.sleep(0.08)
        assert harness.of(InputInContext) == []
        with path.open("a") as record:
            record.write("\n")

        accepted = await harness.wait_for(lambda event: isinstance(event, InputInContext))
        opened = harness.of(TurnStarted)
        assert [(event.keys, event.origin) for event in opened] == [(("fresh",), TurnOrigin.INPUT)]
        assert accepted.turn_id == opened[0].turn_id
        assert harness.of(TurnCompleted) == []

        harness.client.push(ResultMessage(result="done"))
        await harness.wait_for(lambda event: isinstance(event, TurnCompleted))
        harness.client.push(UserMessage(content="fresh input", uuid=wire_id))
        assert await seen(harness, TurnStarted) == opened
        assert harness.of(InputInContext) == [accepted]
        (observation,) = loguru_records.extras(event="claude_opening_input_record_confirmed")
        assert observation["wire_id"] == wire_id
        assert isinstance(observation["submit_to_accept_ms"], float)
    finally:
        await harness.stop()


@pytest.mark.parametrize("reported_session", ["session-1", "session-2"])
async def test_a_resumed_input_requires_the_stream_to_bind_its_expected_session(
    tmp_path: Path, reported_session: str
) -> None:
    path = tmp_path / ".claude" / "projects" / "workspace" / "session-1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")
    wire_id = key_uuid("resumed")
    harness = await start(
        tmp_path,
        passive=True,
        resume="session-1",
        environ={"HOME": str(tmp_path)},
        sdk=FakeSDK(defer_init=True),
    )
    try:
        await harness.session.deliver([HarnessInput.of("resumed", "resumed input")])
        path.write_text(
            json.dumps({"type": "user", "sessionId": "session-1", "uuid": wire_id}) + "\n"
        )
        await asyncio.sleep(0.08)
        assert harness.of(InputInContext) == []

        harness.client.push(SystemMessage(subtype="init", data={"session_id": reported_session}))
        await harness.wait_for(lambda event: isinstance(event, SessionStarted))
        if reported_session != "session-1":
            await asyncio.sleep(0.15)
            assert harness.of(TurnStarted) == []
            harness.client.push(UserMessage(content="resumed input", uuid=wire_id))
        accepted = await harness.wait_for(lambda event: isinstance(event, InputInContext))
        assert accepted.key == "resumed"
        assert [(event.turn_id, event.keys) for event in harness.of(TurnStarted)] == [
            (accepted.turn_id, ("resumed",))
        ]
    finally:
        await harness.stop()


async def test_an_earlier_provider_turn_prevents_record_confirmation(tmp_path: Path) -> None:
    path = tmp_path / ".claude" / "projects" / "workspace" / "session-1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")
    wire_id = key_uuid("fresh")
    harness = await start(tmp_path, passive=True, environ={"HOME": str(tmp_path)})
    try:
        await harness.wait_for(lambda event: isinstance(event, SessionStarted))
        await harness.session.deliver([HarnessInput.of("fresh", "fresh input")])
        with path.open("a") as record:
            record.write('{"type":"api-request","sessionId":"session-1"}\n')
            record.write(json.dumps({"type": "user", "sessionId": "session-1", "uuid": wire_id}))
            record.write("\n")
        await asyncio.sleep(0.08)
        assert harness.of(TurnStarted) == []

        harness.client.push(ResultMessage(origin={"kind": "task-notification"}))
        harness.client.push(UserMessage(content="fresh input", uuid=wire_id))
        accepted = await harness.wait_for(lambda event: isinstance(event, InputInContext))
        opened = harness.of(TurnStarted)
        assert [event.keys for event in opened] == [(), ("fresh",)]
        assert accepted.turn_id == opened[1].turn_id
    finally:
        await harness.stop()


async def test_a_recorded_steer_waits_for_its_stream_turn(tmp_path: Path) -> None:
    path = tmp_path / ".claude" / "projects" / "workspace" / "session-1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")
    harness = await start(tmp_path, passive=True, environ={"HOME": str(tmp_path)})
    try:
        await harness.wait_for(lambda event: isinstance(event, SessionStarted))
        await harness.session.deliver([HarnessInput.of("first", "first input")])
        harness.client.push(UserMessage(content="first input", uuid=key_uuid("first")))
        opened = await harness.wait_for(lambda event: isinstance(event, TurnStarted))
        await harness.session.deliver([HarnessInput.of("steer", "steer input")])
        wire_id = key_uuid("steer")
        path.write_text(
            json.dumps({"type": "user", "sessionId": "session-1", "uuid": wire_id}) + "\n"
        )
        await asyncio.sleep(0.08)
        assert [event.key for event in harness.of(InputInContext)] == ["first"]

        harness.client.push(UserMessage(content="steer input", uuid=wire_id))
        accepted = await harness.wait_for(
            lambda event: isinstance(event, InputInContext) and event.key == "steer"
        )
        assert accepted.turn_id == opened.turn_id
        assert harness.of(TurnStarted) == [opened]
    finally:
        await harness.stop()


async def test_an_input_written_during_a_tool_is_absorbed_into_the_running_turn(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        ticket = await first_turn(harness)
        await harness.session.deliver([HarnessInput.of("steer", "also this")])
        assert (await seen(harness, InputReceived))[-1].signal is AckSignal.WEAK
        assert await seen(harness, InputInContext) == []
        replay(harness.client, "absorbed_at_tool", "turn", first="first", steer="steer")
        outcome = await asyncio.wait_for(ticket.outcome(), 2)
        context = await seen(harness, InputInContext)
        assert [(e.key, e.turn_id) for e in context] == [
            ("first", ticket.turn_id),
            ("steer", ticket.turn_id),
        ]
        assert [type(e) for e in await seen(harness, TurnStarted)] == [TurnStarted]
        assert len(await seen(harness, TurnCompleted)) == 1
        assert outcome.text == "DONE ZEBRA-7731"
    finally:
        await harness.stop()


async def test_a_deferred_input_becomes_its_own_visible_turn_after_the_result(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        ticket = await first_turn(harness)
        await harness.session.deliver([HarnessInput.of("steer", "late input")])
        replay(harness.client, "deferred_new_turn", "turn1", first="first", steer="steer")
        outcome = await asyncio.wait_for(ticket.outcome(), 2)
        assert outcome.text == "1. Lions ... 120. Owls"
        assert [e.key for e in await seen(harness, InputInContext)] == ["first"]
        replay(harness.client, "deferred_new_turn", "turn2", first="first", steer="steer")
        await asyncio.sleep(0.01)
        started = (await seen(harness, TurnStarted))[1]
        assert started.origin is TurnOrigin.HARNESS
        assert started.cause is HarnessCause.QUEUED_INPUT_REVIVED
        assert started.keys == ("steer",)
        context = (await seen(harness, InputInContext))[-1]
        assert (context.key, context.turn_id) == ("steer", started.turn_id)
        completions = await seen(harness, TurnCompleted)
        assert [c.turn_id for c in completions] == [ticket.turn_id, started.turn_id]
        assert completions[1].text == "Noted: ZEBRA-7731"
        texts = [(e.turn_id, e.text) for e in await seen(harness, AssistantText)]
        assert texts[-1] == (started.turn_id, "Noted: ZEBRA-7731")
    finally:
        await harness.stop()


async def test_a_turn_submitted_right_after_does_not_take_the_deferred_turns_result(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        first = await first_turn(harness)
        await harness.session.deliver([HarnessInput.of("steer", "late input")])
        replay(harness.client, "deferred_new_turn", "turn1", first="first", steer="steer")
        await asyncio.wait_for(first.outcome(), 2)
        second = await send(harness, "next instruction", key="next")
        await asyncio.sleep(0.01)
        replay(harness.client, "deferred_new_turn", "turn2", first="first", steer="steer")
        replay(harness.client, "deferred_new_turn", "next", next="next")
        outcome = await asyncio.wait_for(second.outcome(), 2)
        assert outcome.text == "answer to next"
        completed = {c.turn_id: c.text for c in await seen(harness, TurnCompleted)}
        assert completed[second.turn_id] == "answer to next"
        assert "Noted: ZEBRA-7731" in completed.values()
    finally:
        await harness.stop()


async def test_an_interrupted_turn_ends_and_the_queued_input_revives_as_a_new_turn(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        ticket = await first_turn(harness)
        await harness.session.deliver([HarnessInput.of("steer", "queued before interrupt")])
        replay(harness.client, "interrupt_revive", "interrupted", first="first", steer="steer")
        outcome = await asyncio.wait_for(ticket.outcome(), 2)
        assert outcome.interrupted
        assert len(await seen(harness, InterruptConfirmed)) == 1
        assert [e.key for e in await seen(harness, InputInContext)] == ["first"]
        replay(harness.client, "interrupt_revive", "revived", first="first", steer="steer")
        await asyncio.sleep(0.01)
        assert [e.key for e in await seen(harness, InputInContext)] == ["first", "steer"]
        assert len(await seen(harness, TurnStarted)) == 2, "the marker echo opened no turn"
        assert len(await seen(harness, TurnCompleted)) == 2
    finally:
        await harness.stop()


async def test_a_turn_the_cli_began_on_a_timer_names_the_scheduled_cause(tmp_path: Path) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        replay(harness.client, "background_wake", "timer_wake")
        await asyncio.sleep(0.02)
        [started] = await seen(harness, TurnStarted)
        assert started.cause is HarnessCause.SCHEDULED_WAKE
        assert started.detail == "cron"
        assert len(await seen(harness, TurnCompleted)) == 1
    finally:
        await harness.stop()


async def test_a_write_alone_is_only_a_weak_receipt(tmp_path: Path) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        await harness.session.deliver([HarnessInput.of("k1", "a"), HarnessInput.of("k2", "b")])
        received = await seen(harness, InputReceived)
        assert [(e.key, e.signal) for e in received] == [
            ("k1", AckSignal.WEAK),
            ("k2", AckSignal.WEAK),
        ]
        assert await seen(harness, InputInContext) == []
        sent = [message["uuid"] for message in harness.client.sent]
        assert sent == [key_uuid("k1"), key_uuid("k2")]
    finally:
        await harness.stop()


async def test_images_ride_as_base64_content_blocks(tmp_path: Path) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        image = ImageBlock("image/png", "aGk=")
        await harness.session.deliver([HarnessInput.of("k1", "look", (image,))])
        content = harness.client.sent[0]["message"]["content"]
        assert content == [
            {"type": "text", "text": "look"},
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "aGk="},
            },
        ]
    finally:
        await harness.stop()


async def test_a_resumed_task_result_leaves_the_first_input_waiting_for_its_echo(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, passive=True, resume="session-1")
    try:
        ticket = await first_turn(harness)
        replay(harness.client, "resumed_task_result", "stopped_task")
        prior_result = await harness.wait_for(
            lambda event: isinstance(event, (TurnCompleted, SessionFailed))
        )
        assert isinstance(prior_result, TurnCompleted)
        [prior_turn] = harness.of(TurnStarted)
        assert prior_turn.turn_id == prior_result.turn_id
        assert prior_turn.origin is TurnOrigin.HARNESS
        assert prior_turn.cause is HarnessCause.BACKGROUND_TASK
        assert prior_turn.keys == ()
        assert harness.of(InputInContext) == []

        replay(harness.client, "resumed_task_result", "new_input", first="first")
        outcome = await ticket.outcome()
        _, input_turn = harness.of(TurnStarted)
        assert input_turn.origin is TurnOrigin.INPUT
        assert input_turn.keys == ("first",)
        [context] = harness.of(InputInContext)
        assert context.key == "first"
        assert context.turn_id == input_turn.turn_id == outcome.turn_id
        assert outcome.text == "REPLAY PROBE"
        assert len(harness.of(TurnCompleted)) == 2
        assert harness.of(SessionFailed) == []
    finally:
        await harness.stop()


async def test_a_cli_that_does_not_echo_fails_the_session_instead_of_guessing(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        await first_turn(harness)
        replay(harness.client, "deferred_new_turn", "turn1", first="nobody")
        failed = await harness.wait_for(lambda event: isinstance(event, SessionFailed))
        assert "replay-user-messages" in failed.error
    finally:
        await harness.stop()


# meiva:note
# Found against the real CLI: a SessionStart hook in the user's settings reports before the CLI echoes the
# first input, and read as turn content it opened a harness turn that nothing had begun, so the input's own
# turn joined it and was reported as the CLI's doing.
# meiva:link base/lm/harness/claude/docs/claude.md
def test_a_hook_report_is_about_the_session_not_content_of_a_turn() -> None:
    from base.lm.harness.claude.inbound import MessageKind, message_kind

    assert message_kind("HookEventMessage") is MessageKind.SESSION


def _recorded_blocks(name: str) -> tuple[list[dict[str, Any]], tuple[Any, ...]]:
    path = Path(__file__).parent / "fixtures" / "multi_block_input.json"
    sent: list[dict[str, Any]] = json.loads(path.read_text())["sent"][name]
    blocks = tuple(
        TextBlock(b["text"])
        if b["type"] == "text"
        else ImageBlock(b["source"]["media_type"], b["source"]["data"])
        for b in sent
    )
    return sent, blocks


async def test_a_wake_of_several_messages_is_one_user_message_of_alternating_blocks(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        sent, blocks = _recorded_blocks("images")
        await harness.session.deliver([HarnessInput("wake", blocks)])
        assert harness.client.sent[0]["message"]["content"] == sent, "as the recorded CLI took it"
        replay(harness.client, "multi_block_input", "images", k="wake")
        done = await harness.wait_for(lambda e: isinstance(e, TurnCompleted))
        assert [e.key for e in await seen(harness, InputInContext)] == ["wake"]
        assert done.text == "A=red, B=blue"
    finally:
        await harness.stop()


async def test_several_text_blocks_without_images_stay_separate_blocks(tmp_path: Path) -> None:
    harness = await start(tmp_path, passive=True)
    try:
        sent, blocks = _recorded_blocks("texts")
        await harness.session.deliver([HarnessInput("wake", blocks)])
        assert harness.client.sent[0]["message"]["content"] == sent
        replay(harness.client, "multi_block_input", "texts", k="wake")
        assert [e.key for e in await seen(harness, InputInContext)] == ["wake"]
    finally:
        await harness.stop()
