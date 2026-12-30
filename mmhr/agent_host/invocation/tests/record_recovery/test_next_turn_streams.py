"""Recover timelines with persisted preview rows written by earlier Hosts.

Whoever watches the stream appends to the revision they have, so the projection moves no such row.
"""

from datetime import timedelta
from pathlib import Path

import pytest

from base.api_contracts.conversation.timeline.timeline_v4 import TimelineItemKind, TimelineItemV4
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.paths import harness_sessions_dir
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
)
from mmhr.agent_host.invocation.projected_turn import ProviderTurn
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.settlement.open_turn import OpenTurn
from mmhr.agent_host.invocation.settlement.projection_store import unpublished_turns
from mmhr.agent_host.invocation.tests.record_recovery.claude_record_fixture import (
    SESSION,
    QueuedLane,
    accept_batch,
    from_user,
    record_config,
    record_driver,
    record_host,
    record_path,
    record_time,
    recover,
    seed_legacy_pickup,
    seed_legacy_step,
    write_turn,
)
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.timeline.v4_store import TimelineStoreV4

_REPLY, _THOUGHT = TimelineItemKind.ASSISTANT_MESSAGE, TimelineItemKind.REASONING


def _rows(writes: HostLocalWrites) -> tuple[TimelineItemV4, ...]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return TimelineStoreV4().read_page(conn, limit=100).items


def _order(writes: HostLocalWrites) -> list[str]:
    """What the user sees, in order: the text of an input, and the kind of any other row."""
    return [
        row.payload if row.kind is TimelineItemKind.USER_MESSAGE else row.kind.value
        for row in _rows(writes)
        if row.source != "now_shown"
    ]


def _draft(writes: HostLocalWrites) -> list[TimelineItemV4]:
    return [row for row in _rows(writes) if row.item_id == "draft"]


def _published(writes: HostLocalWrites) -> bool:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return not unpublished_turns(conn)


async def _two_turns(
    home: Path, live: set[TimelineItemKind]
) -> tuple[HostLocalWrites, HostHarnessConfig, LaneRecords, str]:
    """The first turn has ended with these live rows, and the second input was offered."""
    home.mkdir()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    opened = (record_time() - timedelta(seconds=1)).isoformat()
    FileSessionRegistry(harness_sessions_dir(home=writes.node.host_db.parent)).save(
        SessionRecord(AGENT.int, SESSION, str(config.workspace), "", opened, opened, "claude_code")
    )
    first_id, first = accept_batch(writes, from_user("First"))
    lane = LaneRecords(writes, record_time)
    seed_legacy_pickup(writes, [first_id])
    for row in await _record_rows(home.parent / "scratch"):
        if row.kind in live:
            step = TimelineItem(item_id=row.item_id, kind=row.kind.value, payload=row.payload)
            _ = seed_legacy_step(
                writes,
                step,
                turn_id="first",
                provider_turn=ProviderTurn("session", "first"),
                harness=Harness.CLAUDE_CODE,
            )
    write_turn(record_path(config), first, "First")
    second_id, second = accept_batch(writes, from_user("Second"))
    seed_legacy_pickup(writes, [second_id])
    at = (record_time() + timedelta(minutes=1)).isoformat()
    await lane.open_turn(AGENT, OpenTurn("claude_code", "session", "second", at, at, (second_id,)))
    return writes, config, lane, second


async def _record_rows(home: Path) -> list[TimelineItemV4]:
    """The rows that the record of the first turn gives, which have the IDs of its live rows."""
    home.mkdir()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("First"))
    write_turn(record_path(config), key, "First")
    _ = await recover(writes, config)
    return [row for row in _rows(writes) if row.kind in (_REPLY, _THOUGHT)]


@pytest.mark.parametrize("lacking", [_REPLY, _THOUGHT], ids=["earlier step", "last step"])
async def test_a_step_that_was_not_shown_live_does_not_move_the_stream(
    tmp_path: Path, lacking: TimelineItemKind
) -> None:
    [shown] = {_REPLY, _THOUGHT} - {lacking}
    writes, config, lane, second = await _two_turns(tmp_path.resolve() / "host", {shown})
    draft = seed_legacy_step(
        writes,
        TimelineItem(item_id="draft", kind="assistant_message", payload="", activity_pending=True),
        turn_id="second",
        provider_turn=ProviderTurn("session", "second"),
        harness=Harness.CLAUDE_CODE,
    )
    assert draft is not None
    driver = record_driver(writes, config)
    _ = await driver.startup(AGENT)

    assert _draft(writes) == [draft]
    # What was shown is final now, and only a missing reply is worth a word.
    projected = [row for row in _rows(writes) if (row.turn_id or "").startswith("claude_code:")]
    note = [TimelineItemKind.SYSTEM_NOTE] if lacking is _REPLY else []
    assert [row.kind for row in projected if row.inbox_id is None] == [shown, *note]
    assert not _published(writes)

    # The second turn ends too. Its record knows the reply under another ID than the draft.
    write_turn(record_path(config), second, "Second", at=record_time() + timedelta(minutes=2))
    await lane.end_turn(AGENT, ProviderTurn("session", "second"))
    _ = await driver.startup(AGENT)
    assert await driver.catch_up(AGENT, lambda: False)
    assert _order(writes)[:4] == ["First", _REPLY, _THOUGHT, "Second"]
    assert _published(writes)
    assert not await driver.catch_up(AGENT, lambda: False)


async def test_a_turn_that_was_shown_live_is_published_while_the_next_one_streams(
    tmp_path: Path,
) -> None:
    writes, config, _, _ = await _two_turns(tmp_path.resolve() / "host", {_REPLY, _THOUGHT})
    draft = seed_legacy_step(
        writes,
        TimelineItem(item_id="draft", kind="assistant_message", payload="", activity_pending=True),
        turn_id="second",
        provider_turn=ProviderTurn("session", "second"),
        harness=Harness.CLAUDE_CODE,
    )
    _ = await record_driver(writes, config).startup(AGENT)
    assert _draft(writes) == [draft]
    assert _order(writes) == ["First", _REPLY, _THOUGHT, "Second", _REPLY]
    assert _published(writes)


@pytest.mark.parametrize("lacking", [_REPLY, _THOUGHT], ids=["earlier step", "last step"])
async def test_a_step_goes_before_the_next_turn_while_nothing_streams(
    tmp_path: Path, lacking: TimelineItemKind
) -> None:
    writes, config, _, _ = await _two_turns(
        tmp_path.resolve() / "host", {_REPLY, _THOUGHT} - {lacking}
    )
    step = TimelineItem(item_id="next", kind="tool_call", payload="ls")
    _ = seed_legacy_step(
        writes,
        step,
        turn_id="second",
        provider_turn=ProviderTurn("session", "second"),
        harness=Harness.CLAUDE_CODE,
    )
    _ = await record_driver(writes, config).startup(AGENT)
    assert _order(writes) == ["First", _REPLY, _THOUGHT, "Second", "tool_call"]
    assert _published(writes)
