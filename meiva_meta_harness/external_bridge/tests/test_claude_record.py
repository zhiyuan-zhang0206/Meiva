"""Tests for ClaudeRecord projection, timing, images, hold buffer, usage backfill, and liveness."""

import base64
import json
import tracemalloc
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from base.api_contracts.external_bridge.wire import (
    BridgeBackgroundItem,
    BridgePayload,
    BridgeProjection,
)
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    RecordReadBudgetError,
)
from meiva_meta_harness.external_bridge.core.claude.record import ClaudeRecord

_SESSION_ID = "00000000-0000-4000-b000-00000000f020"


def _png_base64() -> str:
    buf = BytesIO()
    Image.new("RGB", (4, 3), color=(10, 120, 200)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _background(
    reader: ClaudeRecord, *, session_active: bool = True, running: frozenset[str] | None = None
) -> tuple[BridgeBackgroundItem, ...]:
    reader.subagents.refresh()
    return reader.background_items(
        session_active=session_active,
        running_commands=frozenset({"bg-1"}) if running is None else running,
        agents_since=None,
    )


def _append_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            _ = fh.write(json.dumps(row) + "\n")


def _assert_user_item(user_item: object) -> None:
    assert isinstance(user_item, BridgeProjection)
    item = user_item.item
    assert item.source == "native"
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


def _inputs(payloads: list[BridgePayload]) -> list[tuple[str | None, str]]:
    return [
        (p.input_key, p.provider_turn_id)
        for p in payloads
        if isinstance(p, BridgeProjection) and p.item.kind == "user_message"
    ]


def test_claude_record_projects_timeline_timing_and_images(tmp_path: Path) -> None:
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
            "timestamp": "2026-12-21T18:55:44.931Z",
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
    payloads = reader.read()
    assert (reader.last_model, reader.last_effort) == ("claude-opus-5-5", "xhigh")
    assert reader.last_cwd == Path("/work/old-proj")
    assert reader.at_end
    assert reader.has_input(bridge_key) and not reader.has_input("other")
    assert _inputs(payloads) == [(bridge_uuid, "turn-1")]
    _assert_rich_projections(list(payloads))


def test_claude_record_holds_user_input_until_assistant_and_repeats_after_restart(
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
    assert [p for p in reader.read() if isinstance(p, BridgeProjection)] == []
    assert reader.has_input(bridge_key)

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
    payloads = reader.read()
    assert [(p.item.kind, p.item.source) for p in payloads if isinstance(p, BridgeProjection)] == [
        ("user_message", "native"),
        ("assistant_message", None),
    ]
    assert _inputs(payloads) == [(bridge_uuid, "p1")]
    held, reply = [p for p in payloads if isinstance(p, BridgeProjection)]
    assert (held.follows, reply.follows) == (None, held.ref)

    # A restarted Bridge reads the same record and produces the same events.
    replayed = ClaudeRecord(record_path, session_id=_SESSION_ID).read()
    assert [p for p in replayed if isinstance(p, BridgeProjection)] == [
        p for p in payloads if isinstance(p, BridgeProjection)
    ]

    # A rewritten file is read again from the start.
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
    rewritten = reader.read()
    [fresh] = [p for p in rewritten if isinstance(p, BridgeProjection)]
    assert (fresh.item.payload, fresh.follows) == ("Fresh", None)


def test_an_effort_level_this_release_does_not_know_is_reported_as_none(tmp_path: Path) -> None:
    record_path = tmp_path / "projects" / "demo" / f"{_SESSION_ID}.jsonl"

    def answer(uuid: str, effort: str) -> dict[str, object]:
        return {
            "type": "assistant",
            "uuid": uuid,
            "timestamp": "2026-12-21T19:00:00Z",
            "perTurnEffort": effort,
            "message": {
                "id": f"msg_{uuid}",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": uuid}],
            },
        }

    _write_jsonl(record_path, [answer("a1", "high")])
    reader = ClaudeRecord(record_path, session_id=_SESSION_ID)
    assert len(reader.read()) == 1 and reader.last_effort == "high"
    _append_jsonl(record_path, [answer("a2", "level-of-a-newer-cli")])
    assert len(reader.read()) == 1
    assert (reader.last_model, reader.last_effort) == ("claude-opus-5-5", None)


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
    _ = reader.read()
    assert _background(reader, session_active=False) == ()

    active = _background(reader)
    by_id = {item.item_id: item for item in active}
    assert {(key, item.parent_id) for key, item in by_id.items()} == {
        ("bg-1", None),
        ("root1", None),
        ("child1", "root1"),
        ("grand1", "child1"),
        ("cycle", "grand1"),
    }
    assert by_id["bg-1"].kind == "command"
    assert by_id["root1"].kind == "agent"
    assert by_id["root1"].working is True

    remaining = _background(reader, running=frozenset())
    assert [item.item_id for item in remaining] == ["root1", "child1", "grand1", "cycle"]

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
                        "<task-notification>"
                        "<task-id>root1</task-id>"
                        "<tool-use-id>call-agent</tool-use-id>"
                        "<status>completed</status>"
                        "</task-notification>"
                    ),
                },
            }
        ],
    )
    _ = reader.read()
    # The ended sub-agent stays listed, idle, above those still running below it.
    ended = _background(reader, running=frozenset())
    assert [(item.item_id, item.working) for item in ended] == [
        ("root1", False),
        ("child1", True),
        ("grand1", True),
        ("cycle", True),
    ]
    child = subagents_dir / "agent-child1.meta.json"
    _ = child.write_text(json.dumps({"parentAgentId": "root1", "finished": True}), encoding="utf-8")
    for name in ("grand1", "cycle"):
        (subagents_dir / f"agent-{name}.meta.json").unlink()
    assert _background(reader, running=frozenset()) == ()


def test_claude_record_streams_oversized_rows_without_widening_spikes(tmp_path: Path) -> None:
    record_path = tmp_path / "projects" / "demo" / f"{_SESSION_ID}.jsonl"
    record_path.parent.mkdir(parents=True, exist_ok=True)
    head = (
        json.dumps(
            {
                "type": "user",
                "uuid": "u-head",
                "timestamp": "2026-12-21T19:00:00Z",
                "cwd": "/work/head",
                "message": {"role": "user", "content": "start"},
            }
        )
        + "\n"
    )
    big_rows = [
        json.dumps(
            {
                "type": "user",
                "uuid": f"u-big-{idx}",
                "timestamp": f"2026-12-21T19:00:0{idx + 1}Z",
                "message": {"role": "user", "content": "x" * (5 * 1024 * 1024)},
            }
        )
        + "\n"
        for idx in range(3)
    ]
    bad = "{not-json\n"
    tail = (
        json.dumps(
            {
                "type": "assistant",
                "uuid": "a-tail",
                "timestamp": "2026-12-21T19:00:09Z",
                "cwd": "/work/tail",
                "message": {
                    "id": "msg_tail",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "Done"}],
                },
            }
        )
        + "\n"
    )
    partial = '{"type":"user","uuid":"u-partial"'
    complete_text = head + "".join(big_rows) + bad + tail
    _ = record_path.write_text(complete_text + partial, encoding="utf-8")

    expected_offsets = [
        len(head.encode()),
        len((head + big_rows[0]).encode()),
        len((head + big_rows[0] + big_rows[1]).encode()),
        len((head + "".join(big_rows)).encode()),
        len(complete_text.encode()),
        # One more read sees only the incomplete trailing line and marks at_end.
        len(complete_text.encode()),
    ]
    reader = ClaudeRecord(record_path, session_id=_SESSION_ID)
    observed_offsets: list[int] = []
    payloads: list[BridgePayload] = []

    tracemalloc.start()
    try:
        while not reader.at_end:
            payloads.extend(reader.read())
            observed_offsets.append(reader.offset)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert observed_offsets == expected_offsets
    assert reader.last_cwd == Path("/work/tail")
    assert reader.last_model == "claude-opus-5-5"
    assert any(
        isinstance(item, BridgeProjection) and item.item.payload == "Done" for item in payloads
    )
    # Streaming 3x 5 MiB rows must stay well under whole-block widening (~45 MiB).
    assert peak < 28 * 1024 * 1024


def test_claude_record_rejects_row_exceeding_max_block_bytes(tmp_path: Path) -> None:
    record_path = tmp_path / "projects" / "demo" / f"{_SESSION_ID}.jsonl"
    record_path.parent.mkdir(parents=True, exist_ok=True)
    head = (
        json.dumps(
            {
                "type": "user",
                "uuid": "u-head",
                "timestamp": "2026-12-21T19:00:00Z",
                "cwd": "/work/head",
                "message": {"role": "user", "content": "start"},
            }
        )
        + "\n"
    )
    oversized = (
        json.dumps(
            {
                "type": "user",
                "uuid": "u-huge",
                "message": {"role": "user", "content": "x" * MAX_BLOCK_BYTES},
            }
        )
        + "\n"
    )
    _ = record_path.write_text(head + oversized, encoding="utf-8")

    reader = ClaudeRecord(record_path, session_id=_SESSION_ID)
    _ = reader.read()
    assert reader.offset == len(head.encode())
    with pytest.raises(RecordReadBudgetError):
        _ = reader.read()
    assert reader.offset == len(head.encode())
