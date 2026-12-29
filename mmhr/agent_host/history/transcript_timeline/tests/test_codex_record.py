from __future__ import annotations

import json
from pathlib import Path

from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.record_file import (
    RecordFile,
)
from base.log import logger
from mmhr.agent_host.history.transcript_timeline.tests.support import (
    inbound,
    window,
)

# meiva:note
# The timeline of a Codex thread read from its rollout: authored samples in the format of `codex app-server` 0.166.0
# (a plain turn with a command, a turn with an image, a message added to a running turn, a file change, an
# interrupt, a compaction and a resume; a web search and an image view; a spawned sub-agent), read through
# the same projection the Claude tests use.
CODEX = "codex"
FIXTURES = Path(__file__).parents[5] / "base/lm/harness/codex/transcript/tests/fixtures/rollout"
INPUTS = {
    "cid-session-1": 1,
    "cid-session-2": 2,
    "cid-session-3": 3,
    "cid-session-added": 4,
    "cid-session-4": 5,
    "cid-session-5": 6,
    "cid-session-6": 7,
    "cid-session-back": 8,
}
SESSION_KINDS = [
    "user_message",
    "assistant_message",
    "tool_call",
    "tool_call_output",
    "assistant_message",
    "user_message",
    "assistant_message",
    "user_message",
    "assistant_message",
    "user_message",
    "tool_call",
    "tool_call_output",
    "assistant_message",
    "user_message",
    "assistant_message",
    "tool_call",
    "tool_call_output",
    "assistant_message",
    "user_message",
    "assistant_message",
    "system_note",
    "user_message",
    "assistant_message",
    "system_note",
    "user_message",
    "assistant_message",
]


def _sent() -> dict[str, list[TimelineItem]]:
    return {key: [inbound(row, f"input {key}")] for key, row in INPUTS.items()}


def _read(tmp_path: Path, text: str) -> RecordFile:
    path = tmp_path / "rollout.jsonl"
    path.write_text(text)
    return RecordFile(path)


def test_a_thread_reads_as_the_conversation_in_file_order(tmp_path: Path) -> None:
    text = (FIXTURES / "session.jsonl").read_text()
    result = window(_read(tmp_path, text), harness=CODEX, sent=_sent())
    items = [projected.item for projected in result.items]
    assert [item.kind for item in items] == SESSION_KINDS
    assert [item.item_id for item in items if item.kind != "tool_call_output"] == [
        f"h{projected.offset}.0"
        for projected in result.items
        if projected.item.kind != "tool_call_output"
    ]
    starts, at = set[int](), 0
    for line in text.splitlines(keepends=True):
        starts.add(at)
        at += len(line.encode())
    assert {projected.offset for projected in result.items} <= starts
    assert [item.inbound_id for item in items if item.kind == "user_message"] == [
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
    ]


def test_a_message_added_to_a_running_turn_is_its_own_input_in_file_order(tmp_path: Path) -> None:
    items = window(
        _read(tmp_path, (FIXTURES / "session.jsonl").read_text()), harness=CODEX, sent=_sent()
    ).items
    texts = [(p.item.kind, p.item.payload) for p in items]
    steer = texts.index(("user_message", "input cid-session-added"))
    assert texts[steer - 1][1] == "\u793a\u4f8b\u547d\u4ee4\u6b63\u5728\u6267\u884c\u3002"
    assert texts[steer + 1][0] == "tool_call", "the command finished after the message was taken in"
    assert len({p.turn for p in items[steer - 1 : steer + 4]}) == 1


def test_a_file_change_a_web_search_an_image_view_and_a_sub_agent_are_calls_with_results(
    tmp_path: Path,
) -> None:
    session = window(
        _read(tmp_path, (FIXTURES / "session.jsonl").read_text()), harness=CODEX, sent=_sent()
    ).items
    patch = next(p for p in session if p.item.source == "patch")
    assert patch.item.payload == "# add: /sample/list.txt\napples"
    tools = window(
        _read(tmp_path, (FIXTURES / "tools.jsonl").read_text()),
        harness=CODEX,
        sent={"cid-tools-1": [inbound(30)]},
    ).items
    assert [(p.item.kind, p.item.source) for p in tools if p.item.kind == "tool_call"] == [
        ("tool_call", "web_search"),
        ("tool_call", "view_image"),
    ]
    spawn = window(
        _read(tmp_path, (FIXTURES / "spawn.jsonl").read_text()),
        harness=CODEX,
        sent={"cid-child-1": [inbound(31)]},
    ).items
    call = next(p for p in spawn if p.item.source == "spawnAgent")
    result = spawn[spawn.index(call) + 1]
    assert (
        result.item.kind == "tool_call_output"
        and "00000000-0000-7000-8000-000000000235" in result.item.payload
    )
    report = spawn[-1].item
    assert (report.kind, report.source) == ("system_note", "background_task")
    assert report.payload.startswith("status:"), "a page shows a notice only as a status line"


def _inflate(node: object, url: str) -> None:
    if is_object_dict(node):
        if node.get("type") in ("input_image", "image"):
            node["image_url"] = url
        for child in node.values():
            _inflate(child, url)
    elif is_object_list(node):
        for child in node:
            _inflate(child, url)


def test_a_picture_in_a_row_never_reaches_an_item(tmp_path: Path) -> None:
    rows = [
        object_of(json.loads, line)
        for line in (FIXTURES / "session.jsonl").read_text().splitlines()
    ]
    huge = "data:image/png;base64," + "A" * 4_000_000
    for row in rows:
        _inflate(row, huge)
    text = "".join(json.dumps(row) + "\n" for row in rows)
    assert len(text) > 8_000_000
    result = window(_read(tmp_path, text), harness=CODEX, sent=_sent())
    shown = json.dumps([p.item.model_dump() for p in result.items])
    assert "base64" not in shown and "AAAA" not in shown
    assert len(shown) < 20_000, "the items of a thread with a large picture are small"


def test_a_row_the_reader_does_not_know_is_skipped_and_reported_once(tmp_path: Path) -> None:
    unknown = '{"timestamp":"2026-01-01T00:00:00.000Z","ordinal":1,"type":"event_msg","payload":{"type":"mystery"}}\n'
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        text = unknown + (FIXTURES / "session.jsonl").read_text() + unknown + unknown
        items = window(_read(tmp_path, text), harness=CODEX, sent=_sent()).items
    finally:
        logger.remove(sink)
    assert [p.item.kind for p in items] == SESSION_KINDS
    assert len([m for m in messages if "event_msg/mystery" in m]) == 1
