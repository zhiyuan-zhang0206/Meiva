from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from heapq import merge
from itertools import dropwhile, groupby

from base.api_contracts.harness.values import TimelineItem, work_item_id
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.session.evidence.record import RecordRow
from base.lm.harness.session.transcript.call_order import in_context_order
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows, scrub
from mmhr.agent_host.history.transcript_timeline.items import (
    ReplyPolicy,
    format_tool_use,
)
from mmhr.agent_host.history.transcript_timeline.project import ProjectedItem
from mmhr.agent_host.history.transcript_timeline.record.read import (
    project_record_rows,
)

from .work_steps import bounded_work_item, work_chat_visibility


def project_work_record(
    harness: str,
    input_key: str | None,
    rows: Sequence[RecordRow],
    *,
    offset: int = 0,
    settled_tools_only: bool = False,
    input_keys: Sequence[str] = (),
    input_offsets: Sequence[tuple[int, str]] = (),
) -> tuple[TimelineItem, ...]:
    for row in rows:
        _ = scrub(row.fields)
    files = tuple(FileRow(offset + row.offset, offset + row.end, row.fields) for row in rows)
    keys = tuple(dict.fromkeys(input_keys if input_key is None else (input_key, *input_keys)))
    inbound = TimelineItem(item_id="input", kind="user_message", payload="")
    projected = project_record_rows(
        files,
        harness=harness,
        policy=ReplyPolicy(explicit_visibility=True, delivery_mode=None),
        render_tool=format_tool_use,
        sent=dict.fromkeys(keys, (inbound,)),
        unread=UnreadRows(),
    )
    attributed = {turn for turn, key in projected.input_turns if key in keys}
    observed = tuple(row for row in projected.items if input_key is None or row.turn in attributed)
    launches = _agy_tool_launches(files) if harness == "antigravity" else {}
    inputs = sorted((*projected.input_offsets, *input_offsets), key=lambda entry: entry[0])
    items = _work_items(observed, inputs, settled_tools_only=settled_tools_only, launches=launches)
    if harness == "codex":
        items = _as_they_ran(items)
    return in_context_order(items, _claude_messages(files) if harness == "claude_code" else {})


def _claude_messages(files: Sequence[FileRow]) -> dict[str, str]:
    """The model message of each call, by item id. Claude Code writes a message as a row for each
    block, and the output of a call that has ended can stand between two of them."""
    messages: dict[str, str] = {}
    for file in files:
        message = file.row.get("message")
        if not is_object_dict(message) or not isinstance(name := message.get("id"), str):
            continue
        blocks = message.get("content")
        for block in blocks if is_object_list(blocks) else ():
            if (
                is_object_dict(block)
                and block.get("type") == "tool_use"
                and isinstance(call := block.get("id"), str)
            ):
                messages[work_item_id("tool_call", call)] = name
    return messages


def _as_they_ran(items: Sequence[TimelineItem]) -> tuple[TimelineItem, ...]:
    """The steps of a Codex record, which writes a call with its output when the call has ended.

    Calls between two other steps stand in the order in which they began, each after the outputs
    that were there by then. This is the order of the events."""
    ordered: list[TimelineItem] = []
    for is_tool, group in groupby(
        items, lambda item: item.kind in {"tool_call", "tool_call_output"}
    ):
        run = tuple(group)
        ordered.extend(_tools_as_they_ran(run) if is_tool else run)
    return tuple(ordered)


def _tools_as_they_ran(run: Sequence[TimelineItem]) -> Sequence[TimelineItem]:
    moments = {item.item_id: _moment(item, place) for place, item in enumerate(run)}
    known = {name: moment for name, moment in moments.items() if moment is not None}
    if len(known) < len(moments):
        return run
    return sorted(run, key=lambda item: known[item.item_id])


def _moment(item: TimelineItem, place: int) -> tuple[datetime, bool, int] | None:
    """When a call began or an output ended. An output that ended as a call began comes first."""
    start, end = _record_time(item.started_at), _record_time(item.ended_at)
    if start is None:
        return None
    if item.kind == "tool_call_output" and end is not None and end > start:
        return end, False, place
    return start, True, place


def _work_items(
    observed: Sequence[ProjectedItem],
    input_offsets: Sequence[tuple[int, str]],
    *,
    settled_tools_only: bool,
    launches: dict[int, datetime],
) -> tuple[TimelineItem, ...]:
    calls = _recorded_calls(observed, settled_tools_only=settled_tools_only)
    call_starts = _call_starts(observed, launches)
    times = tuple(_record_time(row.at) or _record_time(row.item.created_at) for row in observed)
    work: dict[str, tuple[int, TimelineItem]] = {}
    for index, row in enumerate(observed):
        if not _is_work(row, calls):
            continue
        kind = row.item.kind
        item_id = work_item_id(kind, row.call_id or row.block or row.key)
        start, end = _work_span(row, call_starts, times, index)
        item = bounded_work_item(
            row.item.model_copy(update={"item_id": item_id, "started_at": start, "ended_at": end})
        )
        previous = work.get(item_id)
        work[item_id] = (row.offset if previous is None else previous[0], item)
    return _insert_inputs(work.values(), input_offsets)


def _recorded_calls(
    observed: Sequence[ProjectedItem], *, settled_tools_only: bool
) -> set[str | None]:
    calls = {row.call_id for row in observed if row.is_call}
    if not settled_tools_only:
        return calls
    results = Counter(row.call_id for row in observed if row.item.kind == "tool_call_output")
    return {call for call in calls if results[call] == 1}


def _insert_inputs(
    work: Iterable[tuple[int, TimelineItem]], inputs: Sequence[tuple[int, str]]
) -> tuple[TimelineItem, ...]:
    # The delivery key names a batch, whose durable inbox identities the Host expands on write.
    entries = (
        (offset, TimelineItem(item_id=key, kind="user_message", payload=""))
        for offset, key in inputs
    )
    ordered = (item for _, item in merge(entries, work, key=lambda entry: entry[0]))
    # Opening inputs already have their position before the work.
    return tuple(dropwhile(lambda item: item.kind == "user_message", ordered))


def _agy_tool_launches(files: Sequence[FileRow]) -> dict[int, datetime]:
    return {
        row.offset: stamp
        for row in files
        if row.row.get("type") == "GENERIC"
        if isinstance(raw := row.row.get("created_at"), str)
        if (stamp := _record_time(raw)) is not None
    }


def _call_starts(
    observed: Sequence[ProjectedItem], launches: dict[int, datetime]
) -> dict[str, datetime]:
    starts = {
        row.call_id: stamp
        for row in observed
        if row.is_call and row.call_id is not None
        if (stamp := _record_time(row.item.created_at)) is not None
    }
    for row in observed:
        if (
            row.item.kind == "tool_call_output"
            and row.call_id is not None
            and (launch := launches.get(row.offset)) is not None
        ):
            _ = starts.setdefault(row.call_id, launch)
    return starts


def _is_work(row: ProjectedItem, calls: set[str | None]) -> bool:
    kind = row.item.kind
    if kind == "assistant_message":
        return bool(work_chat_visibility(row.text)[0].strip())
    if kind in {"tool_call", "tool_call_output"}:
        return row.call_id in calls
    return kind == "reasoning"


def _record_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _work_span(
    row: ProjectedItem,
    call_starts: dict[str, datetime],
    times: tuple[datetime | None, ...],
    index: int,
) -> tuple[str | None, str | None]:
    item = row.item
    if item.kind == "tool_call_output":
        return _tool_output_span(item, call_starts.get(row.call_id or ""))
    start = _record_time(item.started_at or item.created_at)
    if start is None and item.kind == "tool_call":
        start = call_starts.get(row.call_id or "")
    end = item.ended_at
    if item.kind == "reasoning" and start is not None and end is None:
        end = _reasoning_end(start, item.measured_duration_ms, times, index)
    return start.isoformat() if start is not None else None, end


def _tool_output_span(
    item: TimelineItem, call_start: datetime | None
) -> tuple[str | None, str | None]:
    result_end = _record_time(item.ended_at or item.created_at)
    if call_start is not None and result_end is not None and result_end >= call_start:
        return call_start.isoformat(), result_end.isoformat()
    return item.started_at, item.ended_at


def _reasoning_end(
    start: datetime, measured_ms: int | None, times: tuple[datetime | None, ...], index: int
) -> str | None:
    if measured_ms is not None and measured_ms >= 0:
        try:
            return (start + timedelta(milliseconds=measured_ms)).isoformat()
        except OverflowError:
            return None
    for next_index in range(index + 1, len(times)):
        stamp = times[next_index]
        if stamp is not None and stamp >= start:
            return stamp.isoformat()
    return None
