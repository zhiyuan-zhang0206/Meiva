from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path

from PIL import Image

from base.api_contracts.host.transport.external_bridge import (
    BridgeProjection,
)
from base.lm.harness.codex.desktop import DesktopTurn
from base.lm.harness.session.transcript.projection import COMPACTION_MARKER
from mmhr.external_bridge.core.codex_projection import (
    project_frame,
    project_turn,
)
from mmhr.external_bridge.core.codex_reading import CodexReading


def _tiny_png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (2, 2), (10, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_reasoning_streams_and_finalizes_with_authoritative_timing() -> None:
    reading = CodexReading("thread-proj")
    project_frame(
        reading,
        (
            "item/started",
            {
                "turnId": "t1",
                "startedAtMs": 1_700_000_000_000,
                "item": {"type": "reasoning", "id": "rs-1", "summary": [], "content": []},
            },
        ),
        thread_id="thread-proj",
    )
    project_frame(
        reading,
        (
            "item/reasoning/summaryTextDelta",
            {"turnId": "t1", "itemId": "rs-1", "delta": "Checking ", "summaryIndex": 0},
        ),
        thread_id="thread-proj",
    )
    project_frame(
        reading,
        (
            "item/reasoning/textDelta",
            {"turnId": "t1", "itemId": "rs-1", "delta": "facts", "contentIndex": 0},
        ),
        thread_id="thread-proj",
    )
    project_frame(
        reading,
        (
            "item/completed",
            {
                "turnId": "t1",
                "completedAtMs": 1_700_000_005_000,
                "item": {
                    "type": "reasoning",
                    "id": "rs-1",
                    "summary": ["Checked all facts."],
                    "content": [],
                },
            },
        ),
        thread_id="thread-proj",
    )
    # Empty encrypted reasoning from history with no prior item/started is skipped.
    project_turn(
        reading,
        DesktopTurn.model_validate(
            {
                "id": "t2",
                "status": "completed",
                "items": [{"type": "reasoning", "id": "rs-empty", "summary": [], "content": []}],
            }
        ),
        thread_id="thread-proj",
    )
    projections = [p for p in reading.unsent if isinstance(p, BridgeProjection)]

    assert [p.provider_item_id for p in projections] == ["rs-1", "rs-1", "rs-1", "rs-1"]
    assert projections[0].item.activity_pending is True
    assert projections[0].item.started_at == "2023-11-14T22:13:20+00:00"
    assert projections[0].item.ended_at is None
    assert projections[2].item.payload == "Checking facts"
    assert projections[2].item.activity_pending is True
    final = projections[3].item
    assert final.kind == "reasoning"
    assert final.payload == "Checked all facts."
    assert final.activity_pending is None
    assert final.started_at == "2023-11-14T22:13:20+00:00"
    assert final.ended_at == "2023-11-14T22:13:25+00:00"


def _projections(payloads: Sequence[object]) -> list[BridgeProjection]:
    return [p for p in payloads if isinstance(p, BridgeProjection)]


def test_assistant_text_is_projected_only_when_the_item_completes() -> None:
    thread_id = "thread-proj"
    reading = CodexReading(thread_id)
    item = {"type": "agentMessage", "id": "msg-1", "text": "MEIVA_"}
    project_frame(
        reading,
        ("item/started", {"turnId": "t1", "item": item}),
        thread_id=thread_id,
    )
    project_frame(
        reading,
        ("item/agentMessage/delta", {"turnId": "t1", "itemId": "msg-1", "delta": "MEIVA_H"}),
        thread_id=thread_id,
    )
    assert _projections(reading.unsent) == []

    text = "MEIVA_HIDE_FROM_USER\nBridge work log"
    project_frame(
        reading,
        ("item/completed", {"turnId": "t1", "item": item | {"text": text}}),
        thread_id=thread_id,
    )
    (projection,) = _projections(reading.unsent)
    assert projection.item.reply_mode == "bridge"
    assert projection.item.payload == text
    assert projection.item.activity_pending is None


def _sample_tools_turn(image_path: str) -> DesktopTurn:
    return DesktopTurn.model_validate(
        {
            "id": "t2",
            "status": "completed",
            "items": [
                {
                    "type": "fileChange",
                    "id": "fc-1",
                    "status": "completed",
                    "changes": [{"path": "a.py", "kind": "update", "diff": "+1"}],
                    "completedAtMs": 1_700_000_020_000,
                    "durationMs": 2000,
                },
                {
                    "type": "mcpToolCall",
                    "id": "mcp-1",
                    "server": "docs",
                    "tool": "search",
                    "arguments": {"q": "codex"},
                    "status": "failed",
                    "error": {"message": "boom"},
                },
                {
                    "type": "dynamicToolCall",
                    "id": "dyn-1",
                    "tool": "lookup",
                    "arguments": {"id": 1},
                    "status": "completed",
                    "success": True,
                    "contentItems": [{"text": "ok"}],
                },
                {
                    "type": "collabAgentToolCall",
                    "id": "col-1",
                    "tool": "spawnAgent",
                    "status": "completed",
                    "senderThreadId": "thread-proj",
                    "receiverThreadIds": ["child-1"],
                    "agentsStates": {"child-1": {"status": "pendingInit"}},
                    "prompt": "do work",
                },
                {
                    "type": "webSearch",
                    "id": "ws-1",
                    "query": "meiva",
                    "results": [{"title": "Meiva"}],
                },
                {"type": "imageView", "id": "iv-1", "path": image_path},
                {"type": "sleep", "id": "sl-1", "durationMs": 500},
                {"type": "contextCompaction", "id": "cc-1"},
            ],
        }
    )


def _assert_command_and_history_tools(by_id: dict[str, object]) -> None:
    expected_sources = {
        "cmd-1:call": "command",
        "fc-1:call": "patch",
        "mcp-1:call": "mcp:docs/search",
        "dyn-1:call": "lookup",
        "col-1:call": "spawnAgent",
        "ws-1:call": "web_search",
        "iv-1:call": "view_image",
    }
    for key, source in expected_sources.items():
        item = by_id[key]
        assert isinstance(item, BridgeProjection)
        assert item.item.source == source


def _assert_timing_and_compaction(by_id: dict[str, object]) -> None:
    items = {k: v.item for k, v in by_id.items() if isinstance(v, BridgeProjection)}
    assert (
        items["cmd-1:call"].kind,
        items["cmd-1:call"].activity_pending,
        items["cmd-1:call"].started_at,
        items["cmd-1:output"].kind,
        items["cmd-1:output"].ended_at,
        items["fc-1:output"].started_at,
        items["fc-1:output"].ended_at,
        items["mcp-1:output"].started_at,
        json.loads(items["sl-1:call"].payload),
        items["cc-1"].kind,
        items["cc-1"].note_type,
        items["cc-1"].payload,
    ) == (
        "tool_call",
        None,
        "2023-11-14T22:13:30+00:00",
        "tool_call_output",
        None,
        "2023-11-14T22:13:38+00:00",
        "2023-11-14T22:13:40+00:00",
        None,
        {"durationMs": 500},
        "system_note",
        "compact_summary",
        COMPACTION_MARKER,
    )


def test_tools_compaction_and_timing_fallbacks(tmp_path: Path) -> None:
    reading = CodexReading("thread-proj")
    project_frame(
        reading,
        (
            "item/started",
            {
                "turnId": "t1",
                "item": {
                    "type": "commandExecution",
                    "id": "cmd-1",
                    "command": "echo hi",
                    "cwd": "/repo",
                    "status": "inProgress",
                },
            },
        ),
        thread_id="thread-proj",
        clock=lambda: 1_700_000_010.0,
    )
    project_frame(
        reading,
        (
            "item/completed",
            {
                "turnId": "t1",
                "item": {
                    "type": "commandExecution",
                    "id": "cmd-1",
                    "command": "echo hi",
                    "cwd": "/repo",
                    "status": "completed",
                    "exitCode": 0,
                    "aggregatedOutput": "hi\n",
                    "completedAtMs": 1_700_000_009_000,
                },
            },
        ),
        thread_id="thread-proj",
    )
    project_turn(reading, _sample_tools_turn(str(tmp_path / "a.png")), thread_id="thread-proj")
    by_proj: dict[str, object] = {p.provider_item_id: p for p in _projections(list(reading.unsent))}

    _assert_command_and_history_tools(by_proj)
    _assert_timing_and_compaction(by_proj)


def test_user_message_holds_until_completed_and_projects_images(tmp_path: Path) -> None:
    png = _tiny_png_bytes()
    data_uri = f"data:image/png;base64,{base64.b64encode(png).decode('ascii')}"
    local_img = tmp_path / "shot.png"
    _ = local_img.write_bytes(png)

    reading = CodexReading("thread-proj")
    project_frame(
        reading,
        (
            "item/started",
            {
                "turnId": "t1",
                "item": {
                    "type": "userMessage",
                    "id": "u1",
                    "clientId": "key-1",
                    "content": [{"type": "text", "text": "Look"}],
                },
            },
        ),
        thread_id="thread-proj",
    )
    assert not _projections(list(reading.unsent))
    assert reading.inputs == set()
    project_frame(
        reading,
        (
            "item/completed",
            {
                "turnId": "t1",
                "completedAtMs": 1_700_000_002_000,
                "item": {
                    "type": "userMessage",
                    "id": "u1",
                    "clientId": "key-1",
                    "content": [
                        {"type": "image", "image_url": data_uri},
                        {"type": "localImage", "path": str(local_img)},
                    ],
                },
            },
        ),
        thread_id="thread-proj",
    )
    projections = _projections(list(reading.unsent))

    assert reading.inputs == {"key-1"}
    assert [p.input_key for p in projections] == ["key-1"]
    item = projections[0].item
    assert item.kind == "user_message"
    assert item.source == "native"
    assert item.payload == ""
    assert item.started_at is None and item.ended_at is None
    assert item.images == [data_uri, data_uri]
    assert item.image_dimensions is not None and len(item.image_dimensions) == 2


def test_a_started_tool_has_an_output_row_behind_the_calls_that_run() -> None:
    reading = CodexReading("thread-proj")

    def frame(name: str, phase: str, **fields: object) -> None:
        item = {"type": "commandExecution", "id": name, "command": name, "cwd": "/repo", **fields}
        project_frame(
            reading,
            (f"item/{phase}", {"turnId": "t1", "item": item}),
            thread_id="thread-proj",
            clock=lambda: 1_700_000_010.0,
        )

    frame("one", "started", status="inProgress")
    frame("two", "started", status="inProgress")
    rows = _projections(list(reading.unsent))
    assert [(row.provider_item_id, row.item.activity_pending) for row in rows] == [
        ("one:call", None),
        ("one:output", True),
        ("two:call", None),
        ("two:output", True),
    ]
    assert rows[1].item.payload == ""
    assert rows[1].item.started_at == "2023-11-14T22:13:30+00:00"

    frame("one", "completed", status="completed", exitCode=0, aggregatedOutput="done\n")
    last = _projections(list(reading.unsent))[-1]
    assert (last.provider_item_id, last.item.activity_pending) == ("one:output", None)
    assert "done" in last.item.payload

    frame("three", "started", status="inProgress")
    project_frame(
        reading,
        ("item/started", {"turnId": "t2", "item": {"type": "reasoning", "id": "four"}}),
        thread_id="thread-proj",
        clock=lambda: 1_700_000_020.0,
    )
    # History can still add to a turn after the next one began.
    frame("five", "started", status="inProgress")
    # An update says again what the item followed when it was new.
    assert [
        (row.provider_item_id, None if row.follows is None else row.follows.provider_item_id)
        for row in _projections(list(reading.unsent))
    ] == [
        ("one:call", None),
        ("one:output", "one:call"),
        ("two:call", "one:call"),
        ("two:output", "one:output"),
        ("one:output", "one:call"),
        ("three:call", "one:output"),
        ("three:output", "two:output"),
        ("four", "three:output"),
        ("five:call", "three:call"),
        ("five:output", "three:output"),
    ]
