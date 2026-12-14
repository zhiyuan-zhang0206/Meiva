from collections import Counter
from collections.abc import Sequence

from base.agents.history.timeline_item import TimelineItem
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.project import ProjectedItem, RecordProjector
from base.agents.history.transcript_timeline.record.harness import entry_reader, wire_id
from base.agents.messages.reply_intent import parse_reply_visibility
from base.lm.harness.session.evidence.record import RecordRow
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows, scrub

from .work_steps import bounded_work_item, work_item_id


def project_work_record(
    harness: str,
    input_key: str,
    rows: Sequence[RecordRow],
    *,
    offset: int = 0,
    settled_tools_only: bool = False,
) -> tuple[TimelineItem, ...]:
    for row in rows:
        _ = scrub(row.fields)
    files = tuple(FileRow(offset + row.offset, offset + row.end, row.fields) for row in rows)
    reader = entry_reader(harness, UnreadRows())
    projector = RecordProjector(
        policy=ReplyPolicy(explicit_visibility=True, delivery_mode=None),
        render_tool=format_tool_use,
        wire_id=lambda key: wire_id(harness, key),
    )
    projector.register(input_key, (TimelineItem(item_id="input", kind="inbound_chat", payload=""),))
    projected = projector.feed(reader.entries(files), tail=False, release_held=True)
    attributed = {turn for turn, key in projected.input_turns if key == input_key}
    observed = tuple(row for row in projected.items if row.turn in attributed)
    return _work_items(observed, settled_tools_only=settled_tools_only)


def _work_items(
    observed: Sequence[ProjectedItem], *, settled_tools_only: bool
) -> tuple[TimelineItem, ...]:
    calls = {row.call_id for row in observed if row.is_call}
    if settled_tools_only:
        results = Counter(row.call_id for row in observed if row.item.kind == "code_output")
        calls = {call for call in calls if results[call] == 1}
    items: dict[str, TimelineItem] = {}
    for row in observed:
        if not _is_work(row, calls):
            continue
        kind = row.item.kind
        item_id = work_item_id(kind, row.call_id or row.block or row.key)
        items[item_id] = bounded_work_item(row.item.model_copy(update={"item_id": item_id}))
    return tuple(items.values())


def _is_work(row: ProjectedItem, calls: set[str | None]) -> bool:
    kind = row.item.kind
    if kind == "agent_chat":
        visibility = parse_reply_visibility(row.text)
        return visibility is not None and not visibility[1] and bool(visibility[0])
    if kind in {"agent_code", "code_output"}:
        return row.call_id in calls
    return kind == "agent_reasoning"
