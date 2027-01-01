import asyncio
import json
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.conversation.timeline.timeline_v4 import (
    MAX_STREAM_BUFFER_BYTES,
    RunStateFrame,
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from mmhr.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationReplay,
    ConversationStreams,
)
from mmhr.agent_host.invocation.settlement.open_turn import SeenTurnStarts
from mmhr.domain.timeline.v4_store import TimelineChangesResult

_AGENT = UUID("0190a000-0000-7000-8000-00000000f006")


def _item(
    seq: int,
    rev: int,
    item_id: str,
    *,
    kind: TimelineItemKind = TimelineItemKind.ASSISTANT_MESSAGE,
    status: TimelineItemStatus = TimelineItemStatus.STREAMING,
    payload: str = "",
) -> TimelineItemV4:
    return TimelineItemV4(
        seq=str(seq),
        rev=str(rev),
        item_id=item_id,
        kind=kind,
        status=status,
        payload=payload,
    )


_IDLE = RunStateFrame(run_status="idle")
_RUNNING = RunStateFrame(run_status="running", active_turn_id="turn-1")


def _replay(
    head_rev: int, *items: TimelineItemV4, run: RunStateFrame = _IDLE
) -> ConversationReplay:
    return ConversationReplay(TimelineChangesResult(head_rev, head_rev, items, None), (run,))


async def test_upsert_and_coalesced_deltas_and_terminal_finalize() -> None:
    streams = ConversationStreams(flush_interval_s=0.01)

    async def authorize() -> None:
        return

    async with streams.subscribe(_AGENT, authorize) as frames:
        start = _item(1, 1, "m1", status=TimelineItemStatus.STREAMING, payload="hi ")
        streams.publish_upsert(_AGENT, start)
        raw_start = await asyncio.wait_for(anext(frames), 1)
        assert b"id: 1\nevent: item_upsert\n" in raw_start
        assert json.loads(raw_start.split(b"data: ", 1)[1])["delta_seq"] == 0

        streams.publish_delta(_AGENT, "m1", "1", "there")
        streams.publish_delta(_AGENT, "m1", "1", "!")
        raw_delta = await asyncio.wait_for(anext(frames), 1)
        assert b"id:" not in raw_delta
        assert b"event: item_delta\n" in raw_delta
        delta_data = object_of(json.loads, raw_delta.split(b"data: ", 1)[1])
        assert delta_data == {
            "type": "item_delta",
            "item_id": "m1",
            "base_rev": "1",
            "delta_seq": 1,
            "delta": "there!",
        }

        final = _item(1, 2, "m1", status=TimelineItemStatus.COMPLETED, payload="hi there!")
        streams.publish_upsert(_AGENT, final)
        raw_final = await asyncio.wait_for(anext(frames), 1)
        assert b"id: 2\nevent: item_upsert\n" in raw_final
        final_data = object_of(json.loads, raw_final.split(b"data: ", 1)[1])
        assert is_object_dict(final_data)
        assert final_data["delta_seq"] is None
        final_item = final_data["item"]
        assert is_object_dict(final_item)
        assert final_item["status"] == "completed"


async def test_delta_buffer_cap_emits_truncated_upsert() -> None:
    streams = ConversationStreams(flush_interval_s=0.0)

    async def authorize() -> None:
        return

    async with streams.subscribe(_AGENT, authorize) as frames:
        streams.publish_upsert(_AGENT, _item(1, 1, "m1", payload=""))
        _ = await anext(frames)
        streams.publish_delta(_AGENT, "m1", "1", "x" * (MAX_STREAM_BUFFER_BYTES + 10))
        raw = await asyncio.wait_for(anext(frames), 1)
        assert b"event: item_upsert\n" in raw
        payload = object_of(json.loads, raw.split(b"data: ", 1)[1])
        assert is_object_dict(payload)
        item = payload["item"]
        assert is_object_dict(item)
        assert item["body_state"] == TimelineBodyState.TRUNCATED.value


async def test_slow_consumer_drops_oldest_delta_and_self_heals() -> None:
    streams = ConversationStreams(flush_interval_s=0.0)

    async def authorize() -> None:
        return

    async with streams.subscribe(_AGENT, authorize) as frames:
        streams.publish_upsert(_AGENT, _item(1, 1, "m1", payload=""))
        for idx in range(80):
            streams.publish_delta(_AGENT, "m1", "1", f"c{idx}")
        seen_upsert = False
        for _ in range(70):
            raw = await asyncio.wait_for(anext(frames), 1)
            if b"event: item_upsert\n" in raw and b"c79" in raw:
                seen_upsert = True
                break
        assert seen_upsert


async def test_reconnect_replay_and_resync() -> None:
    streams = ConversationStreams(flush_interval_s=0.0)
    replayed = _item(2, 5, "m2", status=TimelineItemStatus.COMPLETED, payload="done")

    async def authorize() -> None:
        return

    async def replay_ok(after_rev: int) -> ConversationReplay:
        assert after_rev == 4
        return _replay(5, replayed)

    async with streams.subscribe(_AGENT, authorize, after_rev=4, read_replay=replay_ok) as frames:
        raw = await asyncio.wait_for(anext(frames), 1)
        assert raw.startswith(b"event: item_upsert\n") and b'"replay":true' in raw
        assert (await asyncio.wait_for(anext(frames), 1)).startswith(b"id: 5\nevent: run_state")

    async def replay_behind(_after_rev: int) -> ConversationReplay:
        return ConversationReplay(TimelineChangesResult(300, 500, (), "cursor_behind"), (_IDLE,))

    async with streams.subscribe(
        _AGENT, authorize, after_rev=1, read_replay=replay_behind
    ) as frames:
        raw = await asyncio.wait_for(anext(frames), 1)
        assert b"event: resync\n" in raw
        assert json.loads(raw.split(b"data: ", 1)[1])["reason"] == "cursor_behind"


async def test_subscription_rechecks_authority_before_emitting() -> None:
    streams = ConversationStreams(flush_interval_s=0.0)
    granted = True

    async def authorize() -> None:
        if not granted:
            raise PermissionError

    async with streams.subscribe(_AGENT, authorize) as frames:
        streams.publish_upsert(_AGENT, _item(1, 1, "m1", status=TimelineItemStatus.COMPLETED))
        granted = False
        with pytest.raises(PermissionError):
            _ = await anext(frames)


class _Database:
    """The rows and the run state a stream reads when it catches up."""

    def __init__(self) -> None:
        self.rows: list[TimelineItemV4] = []
        self.run = _IDLE
        self.cursors: list[int] = []

    def write(self, item_id: str) -> TimelineItemV4:
        rev = len(self.rows) + 1
        item = _item(rev, rev, item_id, status=TimelineItemStatus.COMPLETED, payload=item_id)
        self.rows.append(item)
        return item

    async def read(self, after_rev: int) -> ConversationReplay:
        self.cursors.append(after_rev)
        changed = tuple(row for row in self.rows if int(row.rev) > after_rev)
        return _replay(len(self.rows), *changed, run=self.run)


async def _authorized() -> None:
    return


async def _next(frames: AsyncIterator[bytes]) -> tuple[str, str]:
    """The next frame as its type and the row or turn it names."""
    raw = await asyncio.wait_for(anext(frames), 1)
    frame = TypeAdapter(dict[str, JsonValue]).validate_json(raw.split(b"data: ", 1)[1])
    if frame["type"] == "run_state":
        return str(frame["run_status"]), str(frame["active_turn_id"])
    item = frame["item"]
    assert isinstance(item, dict)
    return "row", str(item["item_id"])


async def test_every_stream_starts_with_the_run_state_and_follows_its_changes() -> None:
    streams, database = ConversationStreams(), _Database()
    async with streams.subscribe(
        _AGENT, _authorized, after_rev=0, read_replay=database.read
    ) as frames:
        assert await _next(frames) == ("idle", "None")
        database.run = _RUNNING
        streams.changed(_AGENT)
        assert await _next(frames) == ("running", "turn-1")
        # A replay closes its batch even when the running turn has not changed.
        _ = database.write("step")
        streams.changed(_AGENT)
        assert await _next(frames) == ("row", "step")
        assert await _next(frames) == ("running", "turn-1")
        database.run = _IDLE
        streams.changed(_AGENT)
        assert await _next(frames) == ("idle", "None")

    database.run = _RUNNING
    async with streams.subscribe(
        _AGENT, _authorized, after_rev=1, read_replay=database.read
    ) as frames:
        assert await _next(frames) == ("running", "turn-1")


async def test_rows_written_without_being_published_follow_with_the_end_of_the_turn() -> None:
    streams, database = ConversationStreams(), _Database()
    database.run = _RUNNING
    async with streams.subscribe(
        _AGENT, _authorized, after_rev=0, read_replay=database.read
    ) as frames:
        assert await _next(frames) == ("running", "turn-1")
        streams.publish_upsert(_AGENT, database.write("live"))
        _ = database.write("recorded")
        streams.publish_upsert(_AGENT, database.write("reply"))
        assert [await _next(frames) for _ in range(2)] == [("row", "live"), ("row", "reply")]

        database.run = _IDLE
        streams.changed(_AGENT)
        assert [await _next(frames) for _ in range(2)] == [("row", "recorded"), ("idle", "None")]
        # Read from the first row that was missing, not from the start of the stream.
        assert database.cursors == [0, 1]


async def test_a_stream_without_a_cursor_gets_the_run_state_and_no_earlier_rows() -> None:
    streams, database = ConversationStreams(), _Database()
    _ = database.write("earlier")
    async with streams.subscribe(_AGENT, _authorized, read_replay=database.read) as frames:
        assert await _next(frames) == ("idle", "None")
        _ = database.write("later")
        streams.changed(_AGENT)
        assert await _next(frames) == ("row", "later")


def test_an_attached_turn_has_a_start_before_its_bridge_records_one() -> None:
    starts = SeenTurnStarts()
    clock = iter(("00:01", "00:09"))

    def start(*, running: bool, recorded: str | None = None) -> str | None:
        return starts.start(_AGENT, running=running, recorded=recorded, now=lambda: next(clock))

    assert start(running=True) == "00:01"
    assert start(running=True) == "00:01"
    assert start(running=True, recorded="00:00") == "00:00"
    assert start(running=False) is None
    assert start(running=True) == "00:09"


async def test_preview_reconnect_recovers_activity_without_advancing_the_record_cursor() -> None:
    streams = ConversationStreams(flush_interval_s=0)
    reply = _item(99, 55, "preview:turn-1:reply").model_copy(update={"turn_id": "turn-1"})
    step = _item(
        100,
        56,
        "preview:turn-1:step",
        kind=TimelineItemKind.REASONING,
        status=TimelineItemStatus.COMPLETED,
        payload="worked",
    ).model_copy(update={"turn_id": "turn-1"})

    async def authorize() -> None:
        return

    read_cursors: list[int] = []

    async def replay(after_rev: int) -> ConversationReplay:
        read_cursors.append(after_rev)
        if len(read_cursors) > 1:
            return _replay(1, _item(1, 1, "committed", status=TimelineItemStatus.COMPLETED))
        return _replay(0, run=_RUNNING)

    streams.publish_upsert(_AGENT, reply)
    streams.publish_delta(_AGENT, reply.item_id, reply.rev, "typing")
    streams.publish_upsert(_AGENT, step)
    async with streams.subscribe(_AGENT, authorize, after_rev=0, read_replay=replay) as frames:
        for text in (b"typing", b"worked"):
            raw = await asyncio.wait_for(anext(frames), 1)
            assert raw.startswith(b"event: item_upsert\n") and text in raw
            assert b'"replay":true' in raw
        first = await asyncio.wait_for(anext(frames), 1)
        assert b'"replay_head_rev":"0"' in first and b'"preview_turn_ids":["turn-1"]' in first
        streams.publish_upsert(
            _AGENT,
            reply.model_copy(
                update={
                    "status": TimelineItemStatus.INTERRUPTED,
                    "body_state": TimelineBodyState.UNAVAILABLE,
                }
            ),
        )
        assert b'"body_state":"unavailable"' in await asyncio.wait_for(anext(frames), 1)
        streams.changed(_AGENT)
        committed = await asyncio.wait_for(anext(frames), 1)
        assert committed.startswith(b"event: item_upsert\n") and b'"replay":true' in committed
        final = await asyncio.wait_for(anext(frames), 1)
        assert final.startswith(b"id: 1\nevent: run_state")
        assert b'"replay_head_rev":"1"' in final and b'"preview_turn_ids":[]' in final
    assert read_cursors == [0, 0]

    async def idle(after_rev: int) -> ConversationReplay:
        assert after_rev == 1
        return _replay(1)

    async with streams.subscribe(_AGENT, authorize, after_rev=1, read_replay=idle) as frames:
        assert b"event: run_state" in await asyncio.wait_for(anext(frames), 1)
        with pytest.raises(TimeoutError):
            _ = await asyncio.wait_for(anext(frames), 0.02)
