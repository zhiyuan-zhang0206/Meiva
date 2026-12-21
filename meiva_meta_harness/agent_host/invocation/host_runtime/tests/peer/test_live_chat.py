import asyncio
import json
from uuid import UUID

import pytest

from base.api_contracts.conversation.timeline_v4 import (
    MAX_STREAM_BUFFER_BYTES,
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemStatus,
    TimelineItemV4,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineChangesResult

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
        user_facing=kind is TimelineItemKind.ASSISTANT_MESSAGE,
        payload=payload,
    )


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
        delta_data = json.loads(raw_delta.split(b"data: ", 1)[1])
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
        final_data = json.loads(raw_final.split(b"data: ", 1)[1])
        assert final_data["delta_seq"] is None
        assert final_data["item"]["status"] == "completed"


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
        payload = json.loads(raw.split(b"data: ", 1)[1])
        assert payload["item"]["body_state"] == TimelineBodyState.TRUNCATED.value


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

    async def replay_ok(after_rev: int) -> TimelineChangesResult:
        assert after_rev == 4
        return TimelineChangesResult(head_seq=2, head_rev=5, items=(replayed,), resync_reason=None)

    async with streams.subscribe(_AGENT, authorize, after_rev=4, read_replay=replay_ok) as frames:
        raw = await asyncio.wait_for(anext(frames), 1)
        assert b"id: 5\nevent: item_upsert\n" in raw

    async def replay_behind(_after_rev: int) -> TimelineChangesResult:
        return TimelineChangesResult(
            head_seq=300, head_rev=500, items=(), resync_reason="cursor_behind"
        )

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
