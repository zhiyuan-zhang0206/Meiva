"""Tests for ClaudeRecord projection, timing, images, hold buffer, usage backfill, and liveness."""

import base64
import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from base.api_contracts.external_bridge.wire import (
    BridgeProjection,
    BridgeProjectionReset,
    BridgeUsage,
)
from base.lm.harness.claude.delivery import key_uuid
from meiva_meta_harness.external_bridge.core.claude.record import ClaudeRecord
from meiva_meta_harness.external_bridge.core.state import Checkpoint

_SESSION_ID = "00000000-0000-4000-b000-00000000f020"


def _png_base64() -> str:
    buf = BytesIO()
    Image.new("RGB", (4, 3), color=(10, 120, 200)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _append_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            _ = fh.write(json.dumps(row) + "\n")


def _assert_user_item(user_item: object) -> None:
    assert isinstance(user_item, BridgeProjection)
    item = user_item.item
    assert item.source == "bridge"
    assert item.images is not None and item.images[0].startswith("data:image/png;base64,")
    assert item.image_dimensions is not None
    dims = item.image_dimensions[0]
    assert dims is not None and (dims.width, dims.height) == (4, 3)


def _assert_rich_projections(payloads: list[object]) -> None:
    by_kind = {p.item.kind: p for p in payloads if isinstance(p, BridgeProjection)}
    _assert_user_item(by_kind["user_message"])
    reasoning = by_kind["reasoning"].item
    assert (reasoning.started_at, reasoning.ended_at) == (
        "2026-12-21T18:55:41.500000+00:00",
        "2026-12-21T18:55:44+00:00",
    )
    tool_output = by_kind["tool_call_output"].item
    assert (tool_output.started_at, tool_output.ended_at) == (
        "2026-12-21T18:55:44.931000+00:00",
        "2026-12-21T18:55:45.960000+00:00",
    )
    note = by_kind["system_note"].item
    assert (note.note_type, note.note_harness) == ("compact_summary", "claude_code")
    assert by_kind["assistant_message"].item.reply_mode == "bridge"


def _assert_deduped_usage(payloads: list[object]) -> None:
    usages = [p for p in payloads if isinstance(p, BridgeUsage)]
    assert [u.call_id for u in usages] == [
        f"claude:{_SESSION_ID}:msg_001",
        f"claude:{_SESSION_ID}:msg_002",
    ]
    first = usages[0]
    assert (
        first.input_tokens,
        first.output_tokens,
        first.cache_read_tokens,
        first.cache_write_5m,
        first.cache_write_1h,
        first.reasoning_tokens,
    ) == (1320, 150, 1000, 100, 200, 90)


def test_claude_record_projects_timeline_timing_images_and_deduped_usage(tmp_path: Path) -> None:
    record_path = tmp_path / "projects" / "demo" / f"{_SESSION_ID}.jsonl"
    png_b64 = _png_base64()
    bridge_key = "bridge-key-1"
    bridge_uuid = key_uuid(bridge_key)
    rows: list[dict[str, object]] = [
        {
            "type": "relocated",
            "sessionId": _SESSION_ID,
            "relocatedCwd": "/work/claude-proj",
        },
        {
            "type": "user",
            "uuid": bridge_uuid,
            "timestamp": "2026-12-21T18:55:40.000Z",
            "promptId": "turn-1",
            "cwd": "/work/old-proj",
            "origin": {"kind": "human"},
            "message": {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Inspect this image"},
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": png_b64},
                    },
                ],
            },
        },
        {
            "type": "denial-counts",
            "sessionId": _SESSION_ID,
            "consecutive": 0,
            "total": 0,
        },
        {
            "type": "assistant",
            "uuid": "asst-think",
            "timestamp": "2026-12-21T18:55:44.000Z",
            "apiBlockIndex": 0,
            "effort": "xhigh",
            "perTurnEffort": "xhigh",
            "requestedModel": "claude-opus-5-5",
            "thinkingDurationMs": 2500,
            "message": {
                "id": "msg_001",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "stop_reason": "tool_use",
                "content": [{"type": "thinking", "thinking": "Checking files"}],
                "usage": {
                    "input_tokens": 20,
                    "cache_read_input_tokens": 1000,
                    "cache_creation_input_tokens": 300,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 100,
                        "ephemeral_1h_input_tokens": 200,
                    },
                    "output_tokens": 150,
                    "output_tokens_details": {"thinking_tokens": 90},
                },
            },
        },
        {
            "type": "assistant",
            "uuid": "asst-tool",
            "timestamp": "2026-12-21T18:55:44.899Z",
            "apiBlockIndex": 1,
            "effort": "xhigh",
            "message": {
                "id": "msg_001",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Bash",
                        "input": {"command": "ls", "description": "List files"},
                    }
                ],
                "usage": {
                    "input_tokens": 20,
                    "cache_read_input_tokens": 1000,
                    "cache_creation_input_tokens": 300,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 100,
                        "ephemeral_1h_input_tokens": 200,
                    },
                    "output_tokens": 150,
                    "output_tokens_details": {"thinking_tokens": 90},
                },
            },
        },
        {
            "type": "call-started",
            "sessionId": _SESSION_ID,
            "timestamp": "2026-01-01T00:00:00.000Z",
            "toolUseId": "toolu_1",
            "name": "Bash",
            "input": {"command": "ls"},
        },
        {
            "type": "user",
            "uuid": "res-1",
            "timestamp": "2026-12-21T18:55:45.960Z",
            "promptId": "turn-1",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "README.md"}
                ],
            },
        },
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "cmp-1",
            "timestamp": "2026-12-21T18:55:46.000Z",
        },
        {
            "type": "assistant",
            "uuid": "asst-text",
            "timestamp": "2026-12-21T18:55:47.000Z",
            "apiBlockIndex": 0,
            "message": {
                "id": "msg_002",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {"input_tokens": 50, "output_tokens": 10},
            },
        },
    ]
    _write_jsonl(record_path, rows)

    reader = ClaudeRecord(record_path, session_id=_SESSION_ID)
    point, payloads, openings = reader.read(
        Checkpoint(0, "", "", 0, "", 0),
        match_wire_id=lambda wid: bridge_key if wid == bridge_uuid else None,
    )
    assert (reader.last_model, reader.last_effort) == ("claude-opus-5-5", "xhigh")
    assert reader.last_cwd == Path("/work/old-proj")
    assert point.usage_offset == record_path.stat().st_size
    assert reader.observed_keys((bridge_key, "other")) == frozenset({bridge_key})
    assert [(o.native_key, o.turn_id) for o in openings] == [(bridge_key, "turn-1")]
    _assert_rich_projections(list(payloads))
    _assert_deduped_usage(list(payloads))


def test_claude_record_holds_user_input_until_assistant_and_backfills_usage(
    tmp_path: Path,
) -> None:
    record_path = tmp_path / "projects" / "demo" / f"{_SESSION_ID}.jsonl"
    bridge_key = "held-key"
    bridge_uuid = key_uuid(bridge_key)
    _write_jsonl(
        record_path,
        [
            {
                "type": "user",
                "uuid": bridge_uuid,
                "timestamp": "2026-12-21T19:00:00Z",
                "promptId": "p1",
                "message": {"role": "user", "content": "Hello"},
            }
        ],
    )
    reader = ClaudeRecord(record_path, session_id=_SESSION_ID)
    point, payloads, openings = reader.read(
        Checkpoint(0, "", "", 0, "", 0),
        match_wire_id=lambda wid: bridge_key if wid == bridge_uuid else None,
    )
    assert [p for p in payloads if isinstance(p, BridgeProjection)] == []
    assert openings == []
    assert reader.observed_keys((bridge_key,)) == frozenset({bridge_key})

    _append_jsonl(
        record_path,
        [
            {
                "type": "assistant",
                "uuid": "a1",
                "timestamp": "2026-12-21T19:00:02Z",
                "message": {
                    "id": "msg_h1",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "Hi!"}],
                    "usage": {"input_tokens": 12, "output_tokens": 4},
                },
            }
        ],
    )
    point, payloads, openings = reader.read(
        point, match_wire_id=lambda wid: bridge_key if wid == bridge_uuid else None
    )
    assert [(p.item.kind, p.item.source) for p in payloads if isinstance(p, BridgeProjection)] == [
        ("user_message", "bridge"),
        ("assistant_message", None),
    ]
    assert [(o.native_key, o.turn_id) for o in openings] == [(bridge_key, "p1")]

    # Simulate legacy checkpoint where usage_offset lags behind offset.
    backfill_reader = ClaudeRecord(record_path, session_id=_SESSION_ID)
    _, backfill_payloads, backfill_openings = backfill_reader.read(
        replace(point, usage_offset=0),
    )
    assert backfill_openings == []
    assert [p for p in backfill_payloads if isinstance(p, BridgeProjection)] == []
    assert [u.call_id for u in backfill_payloads if isinstance(u, BridgeUsage)] == [
        f"claude:{_SESSION_ID}:msg_h1"
    ]

    # Truncating the file emits BridgeProjectionReset and restarts cleanly.
    _write_jsonl(
        record_path,
        [
            {
                "type": "assistant",
                "uuid": "a2",
                "timestamp": "2026-12-21T19:01:00Z",
                "message": {
                    "id": "msg_reset",
                    "role": "assistant",
                    "model": "claude-sonnet-5-5",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "Fresh"}],
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
            }
        ],
    )
    _, reset_payloads, _ = reader.read(point)
    assert isinstance(reset_payloads[0], BridgeProjectionReset)
    assert [u.call_id for u in reset_payloads if isinstance(u, BridgeUsage)] == [
        f"claude:{_SESSION_ID}:msg_reset"
    ]


def test_claude_record_rejects_unknown_reasoning_effort(tmp_path: Path) -> None:
    record_path = tmp_path / "projects" / "demo" / f"{_SESSION_ID}.jsonl"
    _write_jsonl(
        record_path,
        [
            {
                "type": "assistant",
                "uuid": "a1",
                "timestamp": "2026-12-21T19:00:00Z",
                "perTurnEffort": "ultra-secret-new",
                "message": {
                    "id": "msg_bad",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [{"type": "text", "text": "x"}],
                },
            }
        ],
    )
    reader = ClaudeRecord(record_path, session_id=_SESSION_ID)
    with pytest.raises(ValueError, match="Unknown Claude reasoning effort"):
        _ = reader.read(Checkpoint(0, "", "", 0, "", 0))


def test_claude_liveness_tracks_bg_commands_recursive_subagents_and_completion(
    tmp_path: Path,
) -> None:
    record_path = tmp_path / "projects" / "demo" / f"{_SESSION_ID}.jsonl"
    subagents_dir = record_path.parent / _SESSION_ID / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_jsonl(
        record_path,
        [
            {
                "type": "assistant",
                "uuid": "a1",
                "timestamp": "2026-12-21T19:00:00Z",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "call-cmd",
                            "name": "Bash",
                            "input": {"description": "Run watcher"},
                        },
                        {
                            "type": "tool_use",
                            "id": "call-agent",
                            "name": "Agent",
                            "input": {"description": "Refactor module"},
                        },
                    ],
                },
            },
            {
                "type": "user",
                "uuid": "r1",
                "timestamp": "2026-12-21T19:00:01Z",
                "toolUseResult": {"backgroundTaskId": "bg-1"},
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call-cmd", "content": ""}],
                },
            },
            {
                "type": "user",
                "uuid": "r2",
                "timestamp": "2026-12-21T19:00:02Z",
                "toolUseResult": {"agentId": "root1", "isAsync": True, "status": "async_launched"},
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "call-agent", "content": ""}
                    ],
                },
            },
        ],
    )
    # root1 -> child1 (active) -> grand1 (active), child2 (finished), plus a cycle child1 -> root1.
    metas = {
        "agent-root1.meta.json": {"description": "Root agent", "toolUseId": "call-agent"},
        "agent-child1.meta.json": {"description": "Child 1", "parentAgentId": "root1"},
        "agent-grand1.meta.json": {"description": "Grand 1", "parentAgentId": "child1"},
        "agent-child2.meta.json": {
            "description": "Child 2",
            "parentAgentId": "root1",
            "finished": True,
        },
        "agent-cycle.meta.json": {"description": "Cycle", "parentAgentId": "grand1"},
    }
    for name, data in metas.items():
        _ = (subagents_dir / name).write_text(json.dumps(data), encoding="utf-8")

    reader = ClaudeRecord(record_path, session_id=_SESSION_ID)
    point, _, _ = reader.read(Checkpoint(0, "", "", 0, "", 0))
    assert reader.background_items(session_active=False) == ()

    active = reader.background_items(session_active=True)
    by_id = {item.item_id: item for item in active}
    assert set(by_id) == {"bg-1", "root1"}
    assert by_id["bg-1"].kind == "command"
    assert by_id["root1"].kind == "agent"
    assert by_id["root1"].working is True
    assert by_id["root1"].active_descendants_count == 3

    _append_jsonl(
        record_path,
        [
            {
                "type": "user",
                "uuid": "n1",
                "timestamp": "2026-12-21T19:00:10Z",
                "origin": {"kind": "task-notification"},
                "message": {
                    "role": "user",
                    "content": (
                        "<task-id>bg-1</task-id>"
                        "<tool-use-id>call-cmd</tool-use-id>"
                        "<status>completed</status>"
                    ),
                },
            }
        ],
    )
    point, _, _ = reader.read(point)
    remaining = reader.background_items(session_active=True)
    assert [item.item_id for item in remaining] == ["root1"]

    _append_jsonl(
        record_path,
        [
            {
                "type": "user",
                "uuid": "n2",
                "timestamp": "2026-12-21T19:00:20Z",
                "origin": {"kind": "task-notification"},
                "message": {
                    "role": "user",
                    "content": (
                        "<task-id>root1</task-id>"
                        "<tool-use-id>call-agent</tool-use-id>"
                        "<status>completed</status>"
                    ),
                },
            }
        ],
    )
    _, _, _ = reader.read(point)
    assert reader.background_items(session_active=True) == ()
