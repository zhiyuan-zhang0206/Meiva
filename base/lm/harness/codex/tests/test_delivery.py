from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    AckSignal,
    ArpEvent,
    AssistantText,
    HarnessCause,
    InputInContext,
    InputLost,
    InputReceived,
    InputRejected,
    ToolResult,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.codex.frames import (
    INTERNAL_ERROR,
    INVALID_REQUEST,
    JsonObject,
    JsonRpcError,
    as_object,
)
from base.lm.harness.codex.session import SessionClosedError
from base.lm.harness.codex.tests.support import Harness, replay, start
from base.lm.harness.delivery import HarnessInput, ImageBlock, TextBlock
from base.lm.harness.delivery.tests.sent import send


async def seen[E: ArpEvent](harness: Harness, kind: type[E]) -> list[E]:
    await asyncio.sleep(0.01)
    return harness.of(kind)


async def kinds(harness: Harness, *types: type[ArpEvent]) -> list[type[ArpEvent]]:
    await asyncio.sleep(0.01)
    return [type(event) for event in harness.events if isinstance(event, types)]


async def running_turn(harness: Harness) -> str:
    ticket = await send(harness, "one", key="first")
    await harness.turn_started()
    await ticket.started()
    harness.server.emit(
        "item/completed",
        {
            "threadId": harness.server.thread_id,
            "turnId": harness.server.current_turn,
            "item": {"type": "userMessage", "id": "u-0", "clientId": "first"},
        },
    )
    await asyncio.sleep(0.01)
    harness.events.clear()
    return ticket.turn_id


async def test_a_steered_input_is_received_then_enters_the_context_of_the_running_turn(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        turn_id = await running_turn(harness)
        entry = HarnessInput.of("cid-b", "also do this")
        assert not await harness.session.steer(
            SteerCommand(entry, turn_id, harness.session.generation - 1)
        )
        assert await harness.session.steer(SteerCommand(entry, turn_id, harness.session.generation))
        sent = harness.server.params_for("turn/steer")[0]
        assert sent["clientUserMessageId"] == "cid-b"
        assert [type(e) for e in (await seen(harness, InputReceived))] == [InputReceived]
        assert (await seen(harness, InputReceived))[-1].signal is AckSignal.STRONG
        assert (await seen(harness, InputInContext)) == []
        replay(harness.server, "steer_absorbed", "ack2")
        replay(harness.server, "steer_absorbed", "end")
        context = await seen(harness, InputInContext)
        assert [(e.key, e.turn_id) for e in context] == [("cid-b", turn_id)]
        assert len(await seen(harness, TurnCompleted)) == 1
        assert not await harness.session.steer(
            SteerCommand(HarnessInput.of("late", "next"), turn_id, harness.session.generation)
        )
        assert (await seen(harness, TurnCompleted))[0].generation == harness.session.generation
    finally:
        await harness.stop()


async def test_an_input_without_a_completion_event_is_lost_when_the_turn_is_interrupted(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        _ = await running_turn(harness)
        await harness.session.deliver([HarnessInput.of("cid-a", "steer then interrupt")])
        await harness.session.interrupt()
        replay(harness.server, "steer_lost_on_interrupt", "end")
        assert [e.key for e in (await seen(harness, InputLost))] == ["cid-a"]
        assert (await seen(harness, InputInContext)) == []
        order = await kinds(harness, InputLost, TurnCompleted)
        assert order == [InputLost, TurnCompleted]
        assert harness.of(TurnCompleted)[0].interrupted
    finally:
        await harness.stop()


async def test_a_command_completion_of_an_ended_turn_is_not_attributed_to_the_next_turn(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        first = await send(harness, "one")
        await harness.turn_started(1)
        old = harness.server.current_turn
        replay(harness.server, "steer_lost_on_interrupt", "end")
        await asyncio.wait_for(first.outcome(), 2)
        second = await send(harness, "two")
        await harness.turn_started(2)
        await second.started()
        replay(harness.server, "steer_lost_on_interrupt", "late_command", turn=old)
        await asyncio.sleep(0.01)
        assert (await seen(harness, ToolResult)) == []
    finally:
        await harness.stop()


async def test_a_refused_steer_reports_its_own_rpc_result(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        _ = await running_turn(harness)
        harness.server.steer_error = JsonRpcError(INVALID_REQUEST, "no active turn to steer")
        await harness.session.deliver([HarnessInput.of("k1", "a"), HarnessInput.of("k2", "b")])
        rejected = await seen(harness, InputRejected)
        assert [e.key for e in rejected] == ["k1", "k2"]
        assert all("no active turn to steer" in e.reason for e in rejected)
        assert (await seen(harness, InputReceived)) == []
        assert [
            params["clientUserMessageId"] for params in harness.server.params_for("turn/steer")
        ] == ["k1", "k2"]
    finally:
        await harness.stop()


async def test_a_server_failure_is_an_error_not_a_rejection(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        _ = await running_turn(harness)
        harness.server.steer_error = JsonRpcError(INTERNAL_ERROR, "boom")
        with pytest.raises(JsonRpcError):
            await harness.session.deliver([HarnessInput.of("k1", "a")])
        assert (await seen(harness, InputRejected)) == []
    finally:
        await harness.stop()


async def test_delivery_to_an_idle_session_starts_a_turn_carrying_the_input_key(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("k-idle", "hello")])
        start_params = harness.server.params_for("turn/start")[0]
        assert start_params["clientUserMessageId"] == "k-idle"
        started = (await seen(harness, TurnStarted))[0]
        assert (started.origin, started.keys) == (TurnOrigin.INPUT, ("k-idle",))
        assert (await seen(harness, InputReceived))[0].signal is AckSignal.STRONG
        replay(harness.server, "steer_absorbed", "ack2")
        assert (await seen(harness, InputInContext)) == []
        harness.server.emit(
            "item/completed",
            {
                "threadId": harness.server.thread_id,
                "turnId": harness.server.current_turn,
                "item": {"type": "userMessage", "id": "u", "clientId": "k-idle"},
            },
        )
        assert [e.key for e in (await seen(harness, InputInContext))] == ["k-idle"]
        assert (await seen(harness, InputInContext))[0].turn_id == started.turn_id
    finally:
        await harness.stop()


async def test_a_batch_is_delivered_in_order_and_images_ride_with_it(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        _ = await running_turn(harness)
        image = ImageBlock("image/png", "aGk=")
        await harness.session.deliver(
            [HarnessInput.of("k1", "first"), HarnessInput.of("k2", "", (image,))]
        )
        sent = harness.server.params_for("turn/steer")
        assert [p["clientUserMessageId"] for p in sent] == ["k1", "k2"]
        assert sent[1]["input"] == [{"type": "image", "url": "data:image/png;base64,aGk="}]
        assert [e.key for e in (await seen(harness, InputReceived))] == ["k1", "k2"]
    finally:
        await harness.stop()


async def test_a_turn_the_server_began_is_observed_attributed_and_completed_once(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        replay(harness.server, "server_started_turn", "start", turn="srv-turn")
        started = (await seen(harness, TurnStarted))[0]
        assert started.origin is TurnOrigin.HARNESS
        assert started.cause is HarnessCause.UNKNOWN
        replay(harness.server, "server_started_turn", "activity", turn="srv-turn")
        replay(harness.server, "server_started_turn", "end", turn="srv-turn")
        replay(harness.server, "server_started_turn", "end", turn="srv-turn")
        assert [e.turn_id for e in (await seen(harness, AssistantText))] == [started.turn_id]
        completions = await seen(harness, TurnCompleted)
        assert [c.turn_id for c in completions] == [started.turn_id]
    finally:
        await harness.stop()


def _sample_blocks(name: str) -> tuple[list[JsonObject], tuple[TextBlock | ImageBlock, ...]]:
    path = Path(__file__).parent / "fixtures" / "multi_block_input.json"
    parsed = object_of(json.loads, path.read_text())
    raw_sent = as_object(as_object(parsed).get("sent")).get(name)
    assert is_object_list(raw_sent)
    sent: list[JsonObject] = [as_object(item) for item in raw_sent]
    blocks = tuple(
        TextBlock(str(b["text"]))
        if b["type"] == "text"
        else ImageBlock(*_split_data_url(str(b["url"])))
        for b in sent
    )
    return sent, blocks


def _split_data_url(url: str) -> tuple[str, str]:
    head, _, data = url.partition(",")
    return head.removeprefix("data:").removesuffix(";base64"), data


async def test_a_wake_of_several_messages_is_one_input_array_of_alternating_items(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        sent, blocks = _sample_blocks("images")
        await harness.session.deliver([HarnessInput("cid-pictures", blocks)])
        start_params = harness.server.params_for("turn/start")[0]
        assert start_params["clientUserMessageId"] == "cid-pictures"
        assert start_params["input"] == sent, "as the app-server takes it"
        replay(harness.server, "multi_block_input", "images")
        assert [e.key for e in await seen(harness, InputInContext)] == ["cid-pictures"]
        assert (await seen(harness, TurnCompleted))[0].text == "1=green, 2=yellow."
    finally:
        await harness.stop()


async def test_steer_addresses_a_provider_owned_turn_and_reports_native_refusal_once(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        harness.server.emit(
            "turn/started",
            {
                "threadId": harness.server.thread_id,
                "turn": {"id": "native-turn", "status": "inProgress", "items": []},
            },
        )
        opened = await harness.wait_for_event(TurnStarted)
        assert isinstance(opened, TurnStarted) and opened.origin is TurnOrigin.HARNESS
        native = HarnessInput.of("native-steer", "also do this")
        assert await harness.session.steer(SteerCommand(native, opened.turn_id, opened.generation))
        sent = harness.server.params_for("turn/steer")
        assert sent[-1]["expectedTurnId"] == "native-turn"
        assert sent[-1]["clientUserMessageId"] == "native-steer"

        harness.server.steer_error = JsonRpcError(INVALID_REQUEST, "no active turn to steer")
        refused = HarnessInput.of("refused-steer", "send after it ends")
        assert await harness.session.steer(SteerCommand(refused, opened.turn_id, opened.generation))
        assert [event.key for event in await seen(harness, InputRejected)] == ["refused-steer"]
    finally:
        await harness.stop()


async def test_closing_releases_the_deliveries_that_wait_for_a_turn_to_start(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    harness.server.turn_start_gate = asyncio.get_running_loop().create_future()
    session = harness.session
    starting = asyncio.create_task(session.deliver((HarnessInput("a", (TextBlock("one"),)),)))
    queued = asyncio.create_task(session.deliver((HarnessInput("b", (TextBlock("two"),)),)))
    await harness.wait_until(lambda: "turn/start" in harness.server.methods())
    await harness.stop()
    done, waiting = await asyncio.wait({starting, queued}, timeout=1)
    for task in waiting:
        _ = task.cancel()
    assert done == {starting, queued}
    assert starting.exception() is None
    assert isinstance(queued.exception(), SessionClosedError)
    assert harness.server.methods().count("turn/start") == 1
