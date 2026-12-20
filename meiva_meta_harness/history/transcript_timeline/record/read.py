from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime

from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.runtime_locators import RecordBodyBatch, anchor_digest
from meiva_meta_harness.harness.session.transcript.entries import (
    MAIN_RECORD,
    AgentText,
    AnyEntry,
    HumanInput,
    InputRow,
    Reasoning,
)
from meiva_meta_harness.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    Block,
    FileRow,
    RecordFile,
    RecordReadBudgetError,
    UnreadRows,
    ZstdRecordFile,
)
from meiva_meta_harness.history.transcript_timeline.items import ReplyPolicy
from meiva_meta_harness.history.transcript_timeline.project import (
    Projected,
    ProjectedItem,
    RecordProjector,
    with_record_identity,
)
from meiva_meta_harness.history.transcript_timeline.record.harness import (
    entry_reader,
    input_wire_ids,
    reply_key,
    wire_id,
)

# meiva:note
# One window of a Claude session's timeline, read from the end of the record file: blocks are read backwards from
# the window's end until the rows hold `limit` items, so the bytes a request reads follow the size of the window
# and not of the file. The newest window ends at the file's last complete row; a window `before` an item ends where
# that item's row begins. Two things may need more than the window's own rows, and each is looked for further back
# within the read budget: a result's call and the start of the first item's turn. Past the limit a
# result can stand alone. Plain records have a 16 MiB read budget. A continuation advances through
# scanned rows even when none rendered. `size` is the exclusive upper bound of every item's offset.
# meiva:link meiva_meta_harness/harness/docs/transcript-projection.md

MAX_REQUEST_BYTES = MAX_BLOCK_BYTES


# meiva:note
# `turn_start` is where the turn of the newest item begins (the earliest item of that turn that was read), for a live
# read that has to start from the turn it joins.
@dataclass(frozen=True, slots=True)
class Window:
    items: tuple[ProjectedItem, ...]
    before: int | None
    size: int
    turn_start: int | None

    @property
    def has_more(self) -> bool:
        return self.before is not None

    @property
    def timeline_items(self) -> list[TimelineItem]:
        return [projected.item for projected in self.items]


LoadSent = Callable[[datetime, Mapping[str, InputRow]], Mapping[str, Sequence[TimelineItem]]]


def read_window(
    file: RecordFile,
    *,
    harness: str,
    limit: int,
    before: int | None,
    policy: ReplyPolicy,
    render_tool: Callable[[str, Mapping[str, object]], str],
    load_sent: LoadSent,
    unread: UnreadRows,
    anchor: int | None = None,
    floor: int = 0,
    native_session: bool = False,
    live_boundary: bool = False,
) -> Window:
    if limit < 1:
        raise ValueError("A record window needs room for at least one item")
    budget = (
        nullcontext() if isinstance(file, ZstdRecordFile) else file.read_budget(MAX_REQUEST_BYTES)
    )
    with budget:
        rows, start, read, size = _prepare_window(file, before, anchor)
        # An inclusive anchor at the last complete row is still live with partial bytes after it.
        at_tail = (before is None or (live_boundary and before == file.complete_end())) and (
            anchor is None or (bool(rows) and rows[-1].end == file.complete_record_end())
        )

        def project(rows: Sequence[FileRow]) -> Projected:
            return _items_of(
                rows,
                harness=harness,
                tail=at_tail,
                complete_only=anchor is not None,
                policy=policy,
                render_tool=render_tool,
                load_sent=load_sent,
                unread=unread,
                native_session=native_session,
            )

        return _read_blocks(file, rows, start, read, size, floor, limit, project)


def _read_blocks(
    file: RecordFile,
    rows: list[FileRow],
    start: int,
    read: int,
    size: int,
    floor: int,
    limit: int,
    project: Callable[[Sequence[FileRow]], Projected],
) -> Window:
    upper = rows[-1].end if rows else start
    want = BLOCK_BYTES
    projected = project(rows)
    while start > floor and read < MAX_REQUEST_BYTES:
        try:
            block = file.rows_before(start, min(want, MAX_REQUEST_BYTES - read, start - floor))
        except RecordReadBudgetError:
            break
        if block.start >= start:
            break
        rows = [*block.rows, *rows]
        read, start, want = read + start - block.start, block.start, want * 2
        projected = project(rows)
        if len(projected.items) >= limit and _whole(projected, _cut(projected, limit)):
            break
    cut = _cut(projected, limit)
    items = projected.items[cut:]
    before = (items[0].offset if items else start) if start > floor or cut else None
    if before == upper:
        raise RecordReadBudgetError(
            "The record page could not cross this row within its read budget"
        )
    return Window(items, before, size, projected.turn_start)


def _sealed_item(entry: ProjectedItem, batch: RecordBodyBatch) -> TimelineItem:
    item = entry.item
    if item.kind == "agent_chat" and item.publication_key is None:
        item = item.model_copy(
            update={"publication_key": reply_key(batch.harness, entry.key, batch.session_id)}
        )
    return with_record_identity(
        item,
        agent_id=batch.agent_id,
        harness=batch.harness,
        session=batch.session_id,
        offset=entry.offset,
        entry_key=entry.key,
    )


def _sealed_batch_block(
    file: RecordFile, batch: RecordBodyBatch, *, start_anchor: str
) -> Block | None:
    if (
        isinstance(file, ZstdRecordFile)
        or batch.sealed_end - max(0, batch.floor - 1) <= MAX_BLOCK_BYTES
    ):
        return file.sealed_rows(
            batch.floor, batch.sealed_end, anchors=(start_anchor, batch.seal_anchor)
        )
    if not batch.locators:
        return Block(batch.floor, batch.floor, ())
    span_start = min(loc.start for loc in batch.locators)
    span_end = max(loc.end for loc in batch.locators)
    if span_start < batch.floor or span_end > batch.sealed_end:
        return None
    if span_end - max(0, span_start - 1) > MAX_BLOCK_BYTES:
        raise RecordReadBudgetError("The sealed locator span exceeds the read budget")
    lookback = min(
        BLOCK_BYTES,
        span_start - batch.floor,
        max(0, MAX_BLOCK_BYTES - (span_end - span_start) - 1),
    )
    return file.sealed_rows(span_start, span_end, lookback=lookback)


def read_sealed_record_bodies(
    file: RecordFile,
    batch: RecordBodyBatch,
    *,
    start_anchor: str,
    policy: ReplyPolicy,
    render_tool: Callable[[str, Mapping[str, object]], str],
    load_sent: LoadSent,
    unread: UnreadRows,
) -> dict[str, TimelineItem]:
    revision = file.watch_signature()
    if revision is None:
        return {}
    block = _sealed_batch_block(file, batch, start_anchor=start_anchor)
    if block is None or not block.rows:
        return {}
    rows_by_start = {row.offset: row for row in block.rows}
    enriched = file.enrich_sealed_rows(block)
    projected = _items_of(
        enriched.rows,
        harness=batch.harness,
        tail=True,
        complete_only=True,
        policy=policy,
        render_tool=render_tool,
        load_sent=load_sent,
        unread=unread,
    )
    if file.watch_signature() != revision:
        return {}
    items = {entry.item.item_id: entry for entry in projected.items}
    matched: dict[str, TimelineItem] = {}
    for locator in batch.locators:
        if locator.start in enriched.unavailable_offsets:
            continue
        row = rows_by_start.get(locator.start)
        if row is None or row.end != locator.end or anchor_digest(row.row) != locator.anchor:
            continue
        entry = items.get(f"h{locator.start}.{locator.block}")
        if entry is not None:
            matched[locator.seq] = _sealed_item(entry, batch)
    return matched


def _items_of(
    rows: Sequence[FileRow],
    *,
    harness: str,
    tail: bool,
    complete_only: bool,
    policy: ReplyPolicy,
    render_tool: Callable[[str, Mapping[str, object]], str],
    load_sent: LoadSent,
    unread: UnreadRows,
    native_session: bool = False,
) -> Projected:
    wanted = input_wire_ids(harness, rows)
    sent: Mapping[str, Sequence[TimelineItem]] = (
        load_sent(max(row.stamp for row in wanted.values()), wanted) if wanted else {}
    )
    return project_record_rows(
        rows,
        harness=harness,
        tail=tail,
        complete_only=complete_only,
        policy=policy,
        render_tool=render_tool,
        sent=sent,
        unread=unread,
        native_session=native_session,
    )


def project_record_rows(
    rows: Sequence[FileRow],
    *,
    harness: str,
    policy: ReplyPolicy,
    render_tool: Callable[[str, Mapping[str, object]], str],
    sent: Mapping[str, Sequence[TimelineItem]],
    unread: UnreadRows,
    tail: bool = False,
    complete_only: bool = False,
    native_session: bool = False,
) -> Projected:
    """Project a record span with the inputs independently proved to belong to it."""
    projector = RecordProjector(
        policy=policy,
        render_tool=render_tool,
        wire_id=lambda key: wire_id(harness, key),
        native_session=native_session,
    )
    for key, items in sent.items():
        projector.register(key, items)
    reader = entry_reader(harness, unread)
    entries = reader.entries(rows)
    projected = projector.feed(entries, tail=tail and reader.pending_calls, release_held=True)
    if not complete_only:
        return projected
    incomplete = {
        entry.key for entry in entries if isinstance(entry, AgentText) and not entry.complete
    }
    return replace(
        projected,
        items=tuple(item for item in projected.items if item.key not in incomplete),
        input_positions=_record_input_positions(entries),
    )


def _record_input_positions(
    entries: Sequence[AnyEntry],
) -> tuple[tuple[int, str], ...]:
    return tuple(
        (entry.order.seq, entry.wire_id)
        for entry in entries
        if isinstance(entry, HumanInput)
        and entry.wire_id is not None
        and entry.record == MAIN_RECORD
    )


def _cut(projected: Projected, limit: int) -> int:
    """Keep complete rows and include the calls of every result on the page."""
    items = projected.items
    cut = max(len(items) - limit, 0)
    if cut == 0:
        return 0
    calls: dict[str, int] = {}
    for i, item in enumerate(items):
        if item.call_id is not None and (item.is_call or item.item.kind == "code_output"):
            _ = calls.setdefault(item.call_id, i)
    for i in range(len(items) - 1, -1, -1):
        if i < cut:
            break
        item = items[i]
        if item.call_id is not None and (item.is_call or item.item.kind == "code_output"):
            cut = min(cut, calls[item.call_id])
        if i == cut and i > 0 and items[i - 1].offset == item.offset:
            cut -= 1
    return cut


def _whole(projected: Projected, cut: int) -> bool:
    items = projected.items[cut:]
    if not items:
        return True
    calls = {item.call_id for item in items if item.is_call}
    return (items[0].turn is None or items[0].turn in projected.opened_turns) and all(
        item.item.kind != "code_output" or item.call_id is None or item.call_id in calls
        for item in items
    )


# meiva:note
# Provider timing changes revise only reasoning items at their original row IDs. Filtering before
# projection keeps inputs, assistant text, tools, receipts and delivery outside the replay.
# meiva:link meiva_meta_harness/harness/antigravity/docs/antigravity.md
def reasoning_refresh(
    file: RecordFile,
    *,
    harness: str,
    start: int,
    policy: ReplyPolicy,
    render_tool: Callable[[str, Mapping[str, object]], str],
    unread: UnreadRows,
) -> Projected:
    entries = entry_reader(harness, unread).entries(file.rows_after(start).rows)
    projector = RecordProjector(
        policy=policy, render_tool=render_tool, wire_id=lambda key: wire_id(harness, key)
    )
    return projector.feed(
        (entry for entry in entries if isinstance(entry, Reasoning)), tail=False, release_held=True
    )


def _prepare_window(
    file: RecordFile,
    before: int | None,
    anchor: int | None,
) -> tuple[list[FileRow], int, int, int]:
    if before is not None and anchor is not None:
        raise ValueError("A record window cannot use before and anchor together")
    if anchor is None:
        file.prepare(before)
        size = file.size()
        end = file.complete_end() if before is None else before
        if not 0 <= end <= size:
            raise ValueError("The record window boundary is outside the selected record")
        rows: list[FileRow] = []
        start, read = end, 0
    else:
        file.prepare_anchor(anchor)
        size = file.size()
        try:
            row = file.row_at(anchor)
        except RecordReadBudgetError:
            row = None
        if row is None:
            return [], 0, 0, size
        rows = [row]
        start, read = row.offset, row.end - row.offset
    return rows, start, read, size
