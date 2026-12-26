from __future__ import annotations

import json
import tracemalloc
from collections.abc import Mapping
from pathlib import Path
from threading import Event

from base.lm.harness.antigravity.transcript.input_store import (
    MAX_SCAN_BYTES,
    ROW_KEY,
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    IncrementalTranscriptReader,
    TranscriptSnapshot,
)
from base.lm.harness.antigravity.wire.acp import PlannerRowCodec, classify_system_message
from base.lm.harness.session.transcript.record_file import RecordFile


def _dump(row: Mapping[str, object]) -> bytes:
    return (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")


def _write_rows(path: Path, rows: list[dict[str, object]]) -> list[int]:
    offsets: list[int] = []
    with path.open("wb") as handle:
        for row in rows:
            offsets.append(handle.tell())
            _ = handle.write(_dump(row))
    return offsets


def _compaction_rows() -> tuple[list[dict[str, object]], dict[str, str]]:
    giant_output = "X" * (256 * 1024)
    giant_media = "M" * (256 * 1024)
    samples = {
        "bg_launch": (
            "Created At: 2026-03-01T00:00:00Z\n"
            "Tool is running as a background task with task id: conv/task-5\n"
            "Task Description: run tests"
        ),
        "subagent_create": (
            "Created At: 2026-03-01T00:00:01Z\n"
            'Created the following subagent:\n{"conversationId":"child-1"}\n'
        ),
        "msg_sent": 'Created At: 2026-03-01T00:00:02Z\nMessage sent to "child-1".',
        "bg_done": (
            "Created At: 2026-03-01T00:00:03Z\n"
            "Tool is running as a background task with task id: conv/task-6"
        ),
        "sys_notice": (
            "<SYSTEM_MESSAGE>\n"
            "[Message] timestamp=2026-03-01T00:00:04Z sender=child-1 "
            "priority=MESSAGE_PRIORITY_HIGH content=done\n"
            "</SYSTEM_MESSAGE>"
        ),
        "sys_ignored": "<SYSTEM_MESSAGE>\nReminder: stay focused.\n</SYSTEM_MESSAGE>",
        "sys_unknown": "<SYSTEM_MESSAGE>\nunexpected-envelope-shape\n</SYSTEM_MESSAGE>",
        "legacy_content": f"<USER_REQUEST>\n<!-- meiva-input:{'a' * 64} -->\nlegacy\n</USER_REQUEST>",
    }
    rows: list[dict[str, object]] = [
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 1,
            "created_at": "2026-03-01T00:00:00Z",
            "exit_code": 0,
            "content": giant_output,
            ROW_KEY: "spoof-gen",
        },
        {
            "type": "GENERIC",
            "status": "RUNNING",
            "source": "MODEL",
            "step_index": 5,
            "content": samples["bg_launch"],
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 6,
            "content": samples["subagent_create"],
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 7,
            "content": samples["msg_sent"],
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 8,
            "content": samples["bg_done"],
        },
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "source": "USER_EXPLICIT",
            "step_index": 9,
            "created_at": "2026-03-01T00:00:05Z",
            "content": "<USER_REQUEST>\n\n</USER_REQUEST>",
            "media": [
                {"mime_type": "image/png", "inline_data": giant_media},
                {"mime_type": "audio/wav"},
            ],
            ROW_KEY: "spoof-user",
        },
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "source": "USER_EXPLICIT",
            "step_index": 10,
            "content": samples["legacy_content"],
        },
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "source": "SYSTEM",
            "content": samples["sys_notice"],
        },
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "source": "SYSTEM",
            "content": samples["sys_ignored"],
        },
        {
            "type": "SYSTEM_MESSAGE",
            "status": "RUNNING",
            "source": "SYSTEM",
            "content": samples["sys_notice"],
        },
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "source": "SYSTEM",
            "content": samples["sys_unknown"],
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 11,
            "created_at": "2026-03-01T00:00:06Z",
            "model": "example-model",
            "truncated_fields": ["thinking"],
            "content": "reply",
            "thinking": "thought",
            "tool_calls": [{"name": "read_file", "args": {"Path": "a.py"}}],
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_tokens": 2,
            ROW_KEY: "spoof-planner",
        },
        {
            "type": "CHECKPOINT",
            "status": "DONE",
            "created_at": "2026-03-01T00:00:07Z",
            "content": "checkpoint-body",
            "extra_checkpoint_key": {"keep": True},
            ROW_KEY: "spoof-checkpoint",
        },
        {
            "type": "ERROR_MESSAGE",
            "status": "DONE",
            "error": "boom",
            "content": "unused-error-content",
        },
    ]
    return rows, samples


def test_snapshot_and_incremental_reader_compact_unconsumed_fields_and_strip_spoofed_keys(
    tmp_path: Path,
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    rows, samples = _compaction_rows()
    _ = _write_rows(path, rows)

    full = TranscriptSnapshot.read(path)
    inc = IncrementalTranscriptReader().read(path)
    assert inc.rows == full.rows
    assert inc.offsets == full.offsets
    assert inc.file_id == full.file_id
    assert all(ROW_KEY not in row for row in inc.rows)

    _assert_generic_and_user_compaction(inc.rows, samples)
    _assert_system_and_planner_compaction(inc.rows, samples)


def _assert_generic_and_user_compaction(
    rows: list[dict[str, object]], samples: dict[str, str]
) -> None:
    assert "content" not in rows[0] and "created_at" not in rows[0] and "exit_code" not in rows[0]
    assert PlannerRowCodec.launched_command(rows[1]) == "conv/task-5"
    assert rows[2]["content"] == samples["subagent_create"]
    assert rows[3]["content"] == samples["msg_sent"]
    assert rows[4]["content"] == samples["bg_done"]
    assert "content" not in rows[5] and rows[5]["media"] == [{}, {}]
    assert rows[6]["content"] == samples["legacy_content"]


def _assert_system_and_planner_compaction(
    rows: list[dict[str, object]], samples: dict[str, str]
) -> None:
    assert classify_system_message(str(rows[7]["content"])) is not None
    assert "content" not in rows[8] and "content" not in rows[9]
    assert rows[10]["content"] == samples["sys_unknown"]
    assert rows[11] == {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "source": "MODEL",
        "step_index": 11,
        "content": "reply",
        "thinking": "thought",
        "tool_calls": [{"name": "read_file", "args": {"Path": "a.py"}}],
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_read_tokens": 2,
    }
    assert rows[12] == {
        "type": "CHECKPOINT",
        "status": "DONE",
        "created_at": "2026-03-01T00:00:07Z",
        "content": "checkpoint-body",
        "extra_checkpoint_key": {"keep": True},
    }
    assert rows[13] == {"type": "ERROR_MESSAGE", "status": "DONE", "error": "boom"}


def _seed_binding_fixture(
    path: Path, ledger: Path
) -> tuple[list[int], dict[str, object], dict[str, object]]:
    media_blob = "B" * (MAX_SCAN_BYTES + 128 * 1024)
    old_user: dict[str, object] = {
        "type": "USER_INPUT",
        "status": "DONE",
        "source": "USER_EXPLICIT",
        "step_index": 0,
        "content": "<USER_REQUEST>\n\n</USER_REQUEST>",
        "media": [{"mime_type": "image/png", "inline_data": media_blob}],
    }
    old_legacy_user: dict[str, object] = {
        "type": "USER_INPUT",
        "status": "DONE",
        "source": "USER_EXPLICIT",
        "step_index": 1,
        "content": "<USER_REQUEST>\nlegacy-bound\n</USER_REQUEST>",
    }
    spacer: dict[str, object] = {
        "type": "GENERIC",
        "status": "DONE",
        "source": "MODEL",
        "step_index": 2,
        "content": "Z" * (MAX_SCAN_BYTES + 64 * 1024),
    }
    recent_user: dict[str, object] = {
        "type": "USER_INPUT",
        "status": "DONE",
        "source": "USER_EXPLICIT",
        "step_index": 3,
        "content": "<USER_REQUEST>\n\n</USER_REQUEST>",
        "media": [{"mime_type": "image/png", "inline_data": "small"}],
    }
    offsets = _write_rows(path, [old_user, old_legacy_user, spacer, recent_user])
    record_sent_input(ledger, key="k-old", min_offset=0, text_sha256=text_sha256(""), image_count=1)
    record_sent_input(
        ledger, key="k-legacy", min_offset=0, text_sha256=text_sha256("legacy-bound"), image_count=0
    )
    record_bound_inputs(
        ledger,
        {
            offsets[0]: BoundInput("k-old", offsets[0], input_row_digest(old_user)),
            offsets[1]: "k-legacy",
        },
    )
    return offsets, old_user, recent_user


def _assert_matches_full(reader: IncrementalTranscriptReader, path: Path) -> TranscriptSnapshot:
    inc = reader.read(path)
    assert inc.rows == TranscriptSnapshot.read(path).rows
    return inc


def test_reader_handles_late_binding_conflict_unbinding_and_media_only_past_scan_window(
    tmp_path: Path,
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    ledger = inputs_path(path)
    offsets, old_user, recent_user = _seed_binding_fixture(path, ledger)

    reader = IncrementalTranscriptReader()
    first = _assert_matches_full(reader, path)
    assert first.rows[0].get(ROW_KEY) == "k-old" and first.rows[1].get(ROW_KEY) == "k-legacy"
    assert first.rows[0]["media"] == [{}] and ROW_KEY not in first.rows[3]

    record_sent_input(
        ledger, key="k-recent", min_offset=offsets[3], text_sha256=text_sha256(""), image_count=1
    )
    after_sent = _assert_matches_full(reader, path)
    assert after_sent.fresh == TranscriptSnapshot.read(path).fresh
    assert after_sent.rows[3].get(ROW_KEY) == "k-recent"
    assert after_sent.fresh is not None
    assert after_sent.fresh[1][offsets[3]] == BoundInput(
        "k-recent", offsets[3], input_row_digest(recent_user)
    )
    after_sent.persist_bindings()
    assert _assert_matches_full(reader, path).fresh is None

    # Appending a conflicting binding at an old offset (> MAX_SCAN_BYTES behind tail) must unbind it.
    record_bound_inputs(
        ledger, {offsets[0]: BoundInput("k-conflict", offsets[0], input_row_digest(old_user))}
    )
    after_conflict = _assert_matches_full(reader, path)
    assert ROW_KEY not in after_conflict.rows[0]
    assert after_conflict.rows[1].get(ROW_KEY) == "k-legacy"
    assert after_conflict.rows[3].get(ROW_KEY) == "k-recent"

    record_bound_inputs(ledger, {offsets[2]: BoundInput("k-bad-generic", offsets[2], "0" * 64)})
    assert ROW_KEY not in _assert_matches_full(reader, path).rows[2]


def test_reader_handles_same_size_rewrite_prefix_boundaries_and_bad_rows(tmp_path: Path) -> None:
    path = tmp_path / "transcript_full.jsonl"
    # Pad first row so prefix.end straddles the 256 KiB streaming chunk boundary.
    big_row = {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "step_index": 0,
        "content": "P" * (270 * 1024),
    }
    raw_lines = [
        _dump(big_row),
        b"\xff\xfeinvalid-utf8\n",
        b"{not-json\n",
        b"[1, 2, 3]\n",
        _dump({"type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 1, "content": "tail-1"}),
    ]
    _ = path.write_bytes(b"".join(raw_lines))

    prefix = RecordFile(path).count_prefix(cancelled=Event())
    assert prefix is not None and prefix.count == 2

    reader = IncrementalTranscriptReader()
    prefixed = reader.read(path, prefix=prefix)
    assert prefixed.matches_prefix is True
    assert len(prefixed.rows) == 2
    assert prefixed.rows == TranscriptSnapshot.read(path, prefix=prefix).rows

    initial = reader.read(path)
    assert len(initial.rows) == 2
    assert initial.rows == TranscriptSnapshot.read(path).rows

    # Rewrite the tail line with same length and same inode; sentinel digest must trigger full reload.
    content = path.read_bytes()
    assert b"tail-1" in content
    _ = path.write_bytes(content.replace(b"tail-1", b"tail-2"))
    rewritten = reader.read(path)
    assert rewritten.rows == TranscriptSnapshot.read(path).rows
    assert rewritten.rows[-1]["content"] == "tail-2"

    # Append a bad line followed by a valid line; bad line is skipped cleanly.
    with path.open("ab") as handle:
        _ = handle.write(b"{broken\n")
        _ = handle.write(
            _dump({"type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 2, "content": "ok"})
        )
    appended = reader.read(path)
    assert appended.rows == TranscriptSnapshot.read(path).rows
    assert len(appended.rows) == 3
    assert appended.rows[-1]["content"] == "ok"


def test_reader_does_not_retain_duplicate_file_rows_or_giant_dropped_payloads(
    tmp_path: Path,
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    giant = "G" * (1024 * 1024)
    rows: list[dict[str, object]] = []
    for idx in range(16):
        rows.append(
            {
                "type": "GENERIC",
                "status": "DONE",
                "source": "MODEL",
                "step_index": idx,
                "content": giant,
            }
        )
    _ = _write_rows(path, rows)
    assert path.stat().st_size > 16 * 1024 * 1024

    tracemalloc.start()
    reader = IncrementalTranscriptReader()
    snap = reader.read(path)
    cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert len(snap.rows) == 16
    assert all("content" not in row for row in snap.rows)
    assert not hasattr(reader, "_file_rows")
    assert not hasattr(reader, "_offset_index")
    # 16+ MiB file of ordinary GENERIC outputs compacts to kilobytes and streams without whole-file buffering.
    assert cur < 2 * 1024 * 1024
    assert peak < 6 * 1024 * 1024


def test_snapshot_keeps_bounded_manage_control_outputs_and_drops_oversized(tmp_path: Path) -> None:
    path = tmp_path / "transcript_full.jsonl"
    rows: list[dict[str, object]] = [
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 1,
            "content": 'Created At: 2026-12-27T00:00:00Z\nTask "conv/task-1" cancelled.',
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 2,
            "content": "Task: conv/task-2\nStatus: RUNNING\n",
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 3,
            "content": 'You have 1 background task(s) currently running:\n[{"taskId":"conv/task-2","toolName":"run_command"}]',
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 4,
            "content": "No background tasks are currently running.",
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 5,
            "content": "You have 0 active subagent(s).",
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 6,
            "content": "Task: conv/task-big\nStatus: RUNNING\n" + ("X" * (20 * 1024)),
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 7,
            "content": "You have 1 active subagent(s):\n" + ("Y" * (70 * 1024)),
        },
        {
            "type": "GENERIC",
            "status": "DONE",
            "source": "MODEL",
            "step_index": 8,
            "content": 'Task "conv/task-big" cancelled.\n' + ("Z" * (20 * 1024)),
        },
    ]
    _ = _write_rows(path, rows)
    snap = TranscriptSnapshot.read(path)
    for idx in range(5):
        assert snap.rows[idx]["content"] == rows[idx]["content"]
    assert "content" not in snap.rows[5]
    assert "content" not in snap.rows[6]
    assert "content" not in snap.rows[7]
