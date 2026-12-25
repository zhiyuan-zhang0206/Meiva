"""Deterministic synthetic giant-transcript generator for CI and local stress runs.

Generates realistic, zero-PII, multi-megabyte Claude Code and Antigravity JSONL transcripts plus
a ``manifest.json`` into a caller-supplied directory so no large blobs ever enter git.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Literal

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.host.boundary.options import options
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_sent_input,
    request_body,
    text_sha256,
)
from base.lm.harness.claude.delivery import key_uuid
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from scripts.harness_lab.transcript_dataset import MANIFEST_NAME, MANIFEST_VERSION

type Scale = Literal["small", "full"]

_BASE_TIME = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
_CLAUDE_VERSION = "2.1.322"
_CATCH_UP_BYTES = 32 * 1024 * 1024
_MAX_SCAN_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ScaleParams:
    """Size parameters for each synthetic scale preset."""

    giant_line_bytes: int
    long_turns: int
    compactions: int
    large_tool_bytes: int
    subagent_target_bytes: int
    agy_steps: int
    agy_giant_media_bytes: int
    agy_giant_planner_bytes: int
    timeline_rows: int


_SCALE_PRESETS: dict[Scale, ScaleParams] = {
    "small": ScaleParams(
        giant_line_bytes=8 * 1024 * 1024 + 512 * 1024,  # 8.5 MiB single JSONL line
        long_turns=180,
        compactions=6,
        large_tool_bytes=4096,
        subagent_target_bytes=512 * 1024,
        agy_steps=180,
        agy_giant_media_bytes=_MAX_SCAN_BYTES + 512 * 1024,  # 4.5 MiB (> MAX_SCAN_BYTES)
        agy_giant_planner_bytes=256 * 1024,
        timeline_rows=5200,
    ),
    "full": ScaleParams(
        giant_line_bytes=10 * 1024 * 1024,  # 10 MiB single JSONL line
        long_turns=1800,
        compactions=6,
        large_tool_bytes=16 * 1024,
        subagent_target_bytes=_CATCH_UP_BYTES + 2 * 1024 * 1024,  # 34 MiB (> CATCH_UP_BYTES)
        agy_steps=1800,
        agy_giant_media_bytes=5 * 1024 * 1024,
        agy_giant_planner_bytes=5 * 1024 * 1024,
        timeline_rows=6000,
    ),
}


def scale_params(scale: Scale) -> ScaleParams:
    """Return deterministic size parameters for ``scale``."""
    return _SCALE_PRESETS[scale]


def _uid(namespace: int, seq: int) -> str:
    return f"{namespace:08x}-0000-4000-8000-{seq:012x}"


def _stamp(seconds: int) -> str:
    return (_BASE_TIME + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _dump(row: dict[str, object]) -> str:
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n"


def _claude_user_row(
    *,
    session_id: str,
    uuid: str,
    parent_uuid: str | None,
    prompt_id: str,
    content: object,
    ts: str,
    is_sidechain: bool = False,
    agent_id: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "parentUuid": parent_uuid,
        "isSidechain": is_sidechain,
        "promptId": prompt_id,
        "type": "user",
        "message": {"role": "user", "content": content},
        "uuid": uuid,
        "timestamp": ts,
        "cwd": "/synthetic/workspace",
        "sessionId": session_id,
        "version": _CLAUDE_VERSION,
    }
    if agent_id is not None:
        row["agentId"] = agent_id
    return row


def _claude_assistant_row(
    *,
    session_id: str,
    uuid: str,
    parent_uuid: str,
    message_id: str,
    content: list[dict[str, object]],
    stop_reason: str,
    ts: str,
    is_sidechain: bool = False,
    agent_id: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "parentUuid": parent_uuid,
        "isSidechain": is_sidechain,
        "type": "assistant",
        "message": {
            "model": "claude-synthetic",
            "id": message_id,
            "type": "message",
            "role": "assistant",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": 100,
                "cache_creation_input_tokens": 10,
                "cache_read_input_tokens": 50,
                "output_tokens": 20,
            },
        },
        "uuid": uuid,
        "timestamp": ts,
        "cwd": "/synthetic/workspace",
        "sessionId": session_id,
        "version": _CLAUDE_VERSION,
    }
    if agent_id is not None:
        row["agentId"] = agent_id
    return row


def _claude_compact_boundary(
    *, session_id: str, uuid: str, logical_parent: str, ts: str
) -> dict[str, object]:
    return {
        "parentUuid": None,
        "logicalParentUuid": logical_parent,
        "isSidechain": False,
        "type": "system",
        "subtype": "compact_boundary",
        "content": "Compacted",
        "isMeta": False,
        "timestamp": ts,
        "uuid": uuid,
        "level": "info",
        "compactMetadata": {
            "trigger": "auto",
            "preTokens": 120000,
            "postTokens": 4000,
            "durationMs": 500,
        },
        "cwd": "/synthetic/workspace",
        "sessionId": session_id,
        "version": _CLAUDE_VERSION,
    }


def _write_claude_giant_single_line(target: Path, params: ScaleParams) -> dict[str, object]:
    target.parent.mkdir(parents=True, exist_ok=True)
    session_id = _uid(0xC1000001, 1)
    seq = 1
    parent: str | None = None
    with target.open("w", encoding="utf-8") as handle:
        # Turn 1: normal turn before giant line.
        u1 = key_uuid("syn-giant-input-1")
        p1 = _uid(0xC1000002, seq)
        _ = handle.write(
            _dump(
                _claude_user_row(
                    session_id=session_id,
                    uuid=u1,
                    parent_uuid=parent,
                    prompt_id=p1,
                    content="Baseline prompt before giant single-line row.",
                    ts=_stamp(seq),
                )
            )
        )
        seq += 1
        a1 = _uid(0xC1000003, seq)
        _ = handle.write(
            _dump(
                _claude_assistant_row(
                    session_id=session_id,
                    uuid=a1,
                    parent_uuid=u1,
                    message_id="msg_syn_giant_01",
                    content=[{"type": "text", "text": "Baseline reply before giant line."}],
                    stop_reason="end_turn",
                    ts=_stamp(seq),
                )
            )
        )
        parent = a1
        seq += 1

        # Turn 2: contains a single 8.5-10 MiB JSONL line (base64 image + massive tool output).
        u2 = key_uuid("syn-giant-input-2")
        p2 = _uid(0xC1000002, seq)
        _ = handle.write(
            _dump(
                _claude_user_row(
                    session_id=session_id,
                    uuid=u2,
                    parent_uuid=parent,
                    prompt_id=p2,
                    content="Inspect the giant synthetic screenshot.",
                    ts=_stamp(seq),
                )
            )
        )
        seq += 1
        call_id = "toolu_syn_giant_01"
        a2_call = _uid(0xC1000003, seq)
        _ = handle.write(
            _dump(
                _claude_assistant_row(
                    session_id=session_id,
                    uuid=a2_call,
                    parent_uuid=u2,
                    message_id="msg_syn_giant_02",
                    content=[
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": "Read",
                            "input": {"file_path": "/synthetic/workspace/shot.png"},
                        }
                    ],
                    stop_reason="tool_use",
                    ts=_stamp(seq),
                )
            )
        )
        seq += 1
        giant_uuid = _uid(0xC1000004, seq)
        giant_payload = "QUJD" * (params.giant_line_bytes // 4)
        _ = handle.write(
            _dump(
                _claude_user_row(
                    session_id=session_id,
                    uuid=giant_uuid,
                    parent_uuid=a2_call,
                    prompt_id=p2,
                    content=[
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": [
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/png",
                                        "data": giant_payload,
                                    },
                                }
                            ],
                        }
                    ],
                    ts=_stamp(seq),
                )
            )
        )
        seq += 1
        a2_end = _uid(0xC1000003, seq)
        _ = handle.write(
            _dump(
                _claude_assistant_row(
                    session_id=session_id,
                    uuid=a2_end,
                    parent_uuid=giant_uuid,
                    message_id="msg_syn_giant_03",
                    content=[{"type": "text", "text": "Processed giant screenshot row."}],
                    stop_reason="end_turn",
                    ts=_stamp(seq),
                )
            )
        )
        parent = a2_end
        seq += 1

        # Turn 3: normal turn after giant line.
        u3 = key_uuid("syn-giant-input-3")
        p3 = _uid(0xC1000002, seq)
        _ = handle.write(
            _dump(
                _claude_user_row(
                    session_id=session_id,
                    uuid=u3,
                    parent_uuid=parent,
                    prompt_id=p3,
                    content="Follow-up prompt after giant line.",
                    ts=_stamp(seq),
                )
            )
        )
        seq += 1
        a3 = _uid(0xC1000003, seq)
        _ = handle.write(
            _dump(
                _claude_assistant_row(
                    session_id=session_id,
                    uuid=a3,
                    parent_uuid=u3,
                    message_id="msg_syn_giant_04",
                    content=[{"type": "text", "text": "Follow-up reply after giant line."}],
                    stop_reason="end_turn",
                    ts=_stamp(seq),
                )
            )
        )

    return {
        "id": "claude_giant_single_line",
        "harness": "claude_code",
        "path": "cases/claude_giant_single_line/main.jsonl",
        "description": (
            f"Claude transcript with a {params.giant_line_bytes // (1024 * 1024)} MiB+ "
            "single-line base64 tool_result bracketed by normal turns."
        ),
        "expected_min_turns": 3,
    }


def _write_claude_subagent(
    sub_jsonl: Path, sub_meta: Path, *, session_id: str, agent_id: str, target_bytes: int
) -> None:
    sub_jsonl.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "description": "Synthetic giant sub-agent",
        "agentType": "general-purpose",
        "finished": True,
        "requestShape": "background",
    }
    _ = sub_meta.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    chunk_text = "x" * (64 * 1024)
    written = 0
    seq = 1
    parent: str | None = None
    with sub_jsonl.open("w", encoding="utf-8") as handle:
        u0 = _uid(0xC2500001, seq)
        line = _dump(
            _claude_user_row(
                session_id=session_id,
                uuid=u0,
                parent_uuid=parent,
                prompt_id=_uid(0xC2500002, seq),
                content="Run synthetic sub-agent batch.",
                ts=_stamp(seq),
                is_sidechain=True,
                agent_id=agent_id,
            )
        )
        _ = handle.write(line)
        written += len(line.encode("utf-8"))
        parent = u0
        seq += 1

        while written < target_bytes:
            call_id = f"toolu_sub_{seq:06d}"
            a_uuid = _uid(0xC2500003, seq)
            a_line = _dump(
                _claude_assistant_row(
                    session_id=session_id,
                    uuid=a_uuid,
                    parent_uuid=parent,
                    message_id=f"msg_sub_{seq:06d}",
                    content=[
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": "Bash",
                            "input": {"command": f"echo chunk-{seq}"},
                        }
                    ],
                    stop_reason="tool_use",
                    ts=_stamp(seq),
                    is_sidechain=True,
                    agent_id=agent_id,
                )
            )
            _ = handle.write(a_line)
            written += len(a_line.encode("utf-8"))
            seq += 1

            r_uuid = _uid(0xC2500004, seq)
            r_line = _dump(
                _claude_user_row(
                    session_id=session_id,
                    uuid=r_uuid,
                    parent_uuid=a_uuid,
                    prompt_id=_uid(0xC2500002, 1),
                    content=[
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": chunk_text,
                        }
                    ],
                    ts=_stamp(seq),
                    is_sidechain=True,
                    agent_id=agent_id,
                )
            )
            _ = handle.write(r_line)
            written += len(r_line.encode("utf-8"))
            parent = r_uuid
            seq += 1

        final_uuid = _uid(0xC2500003, seq)
        _ = handle.write(
            _dump(
                _claude_assistant_row(
                    session_id=session_id,
                    uuid=final_uuid,
                    parent_uuid=parent,
                    message_id=f"msg_sub_{seq:06d}",
                    content=[{"type": "text", "text": "Synthetic sub-agent finished."}],
                    stop_reason="end_turn",
                    ts=_stamp(seq),
                    is_sidechain=True,
                    agent_id=agent_id,
                )
            )
        )


def _write_claude_long_multi_compaction(target: Path, params: ScaleParams) -> dict[str, object]:
    target.parent.mkdir(parents=True, exist_ok=True)
    session_id = _uid(0xC2000001, 1)
    agent_id = "a0000000000000001"
    sub_dir = target.parent / "subagents"
    sub_jsonl = sub_dir / f"agent-{agent_id}.jsonl"
    sub_meta = sub_dir / f"agent-{agent_id}.meta.json"
    _write_claude_subagent(
        sub_jsonl,
        sub_meta,
        session_id=session_id,
        agent_id=agent_id,
        target_bytes=params.subagent_target_bytes,
    )

    large_blob = "output-line-" * (params.large_tool_bytes // 12)
    seq = 1
    parent: str | None = None
    compact_after = max(1, params.long_turns // 3)
    with target.open("w", encoding="utf-8") as handle:
        for turn in range(1, params.long_turns + 1):
            u_uuid = key_uuid(f"syn-long-input-{turn}")
            prompt_id = _uid(0xC2000002, turn)
            _ = handle.write(
                _dump(
                    _claude_user_row(
                        session_id=session_id,
                        uuid=u_uuid,
                        parent_uuid=parent,
                        prompt_id=prompt_id,
                        content=f"Synthetic turn {turn}.",
                        ts=_stamp(seq),
                    )
                )
            )
            seq += 1
            if turn % 5 == 0:
                call_id = f"toolu_long_{turn:05d}"
                a_call = _uid(0xC2000003, seq)
                _ = handle.write(
                    _dump(
                        _claude_assistant_row(
                            session_id=session_id,
                            uuid=a_call,
                            parent_uuid=u_uuid,
                            message_id=f"msg_long_{turn:05d}_a",
                            content=[
                                {
                                    "type": "tool_use",
                                    "id": call_id,
                                    "name": "Bash",
                                    "input": {"command": f"echo {turn}"},
                                }
                            ],
                            stop_reason="tool_use",
                            ts=_stamp(seq),
                        )
                    )
                )
                seq += 1
                r_uuid = _uid(0xC2000004, seq)
                _ = handle.write(
                    _dump(
                        _claude_user_row(
                            session_id=session_id,
                            uuid=r_uuid,
                            parent_uuid=a_call,
                            prompt_id=prompt_id,
                            content=[
                                {
                                    "type": "tool_result",
                                    "tool_use_id": call_id,
                                    "content": large_blob,
                                }
                            ],
                            ts=_stamp(seq),
                        )
                    )
                )
                seq += 1
                prev_uuid = r_uuid
            else:
                prev_uuid = u_uuid

            a_end = _uid(0xC2000003, seq)
            _ = handle.write(
                _dump(
                    _claude_assistant_row(
                        session_id=session_id,
                        uuid=a_end,
                        parent_uuid=prev_uuid,
                        message_id=f"msg_long_{turn:05d}_b",
                        content=[{"type": "text", "text": f"Synthetic reply {turn}."}],
                        stop_reason="end_turn",
                        ts=_stamp(seq),
                    )
                )
            )
            parent = a_end
            seq += 1

            # Six consecutive compact_boundary compactions with compact summary rows.
            if turn == compact_after:
                for c_idx in range(1, params.compactions + 1):
                    c_uuid = _uid(0xC2000005, c_idx)
                    _ = handle.write(
                        _dump(
                            _claude_compact_boundary(
                                session_id=session_id,
                                uuid=c_uuid,
                                logical_parent=parent,
                                ts=_stamp(seq),
                            )
                        )
                    )
                    seq += 1
                    sum_uuid = _uid(0xC2000006, c_idx)
                    sum_row = _claude_user_row(
                        session_id=session_id,
                        uuid=sum_uuid,
                        parent_uuid=c_uuid,
                        prompt_id=_uid(0xC2000007, c_idx),
                        content=f"Synthetic summary {c_idx}.",
                        ts=_stamp(seq),
                    )
                    sum_row["isVisibleInTranscriptOnly"] = True
                    sum_row["isCompactSummary"] = True
                    _ = handle.write(_dump(sum_row))
                    parent = sum_uuid
                    seq += 1

    return {
        "id": "claude_long_multi_compaction",
        "harness": "claude_code",
        "path": "cases/claude_long_multi_compaction/main.jsonl",
        "description": (
            f"Claude {params.long_turns}-turn session with {params.compactions} consecutive "
            "compact_boundary rows, large tool outputs, and a sub-agent JSONL."
        ),
        "subagents": [
            f"cases/claude_long_multi_compaction/subagents/agent-{agent_id}.jsonl",
            f"cases/claude_long_multi_compaction/subagents/agent-{agent_id}.meta.json",
        ],
        "expected_min_turns": min(params.long_turns, 1024),  # LEDGER_TURNS_LIMIT = 1024
    }


def _write_agy_final_pair(handle: BinaryIO, ledger_file: Path, step: int, sec: int) -> None:
    final_prompt = "Post-giant final Antigravity prompt."
    final_offset = handle.tell()
    record_sent_input(
        ledger_file,
        key="agy-syn-final",
        min_offset=final_offset,
        text_sha256=text_sha256(request_body(final_prompt) or final_prompt),
        image_count=0,
        media_count=0,
    )
    _ = handle.write(
        _dump(
            {
                "step_index": step,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "created_at": _stamp(sec),
                "content": f"<USER_REQUEST>\n{final_prompt}\n</USER_REQUEST>",
            }
        ).encode("utf-8")
    )
    _ = handle.write(
        _dump(
            {
                "step_index": step + 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "created_at": _stamp(sec + 1),
                "content": "Post-giant final Antigravity reply.",
                "input_tokens": 120,
                "output_tokens": 16,
            }
        ).encode("utf-8")
    )


def _agy_step_row(
    idx: int,
    step: int,
    sec: int,
    *,
    params: ScaleParams,
    giant_step_idx: int,
    media_blob: str,
    planner_blob: str,
    ledger_file: Path,
    offset: int,
) -> dict[str, object]:
    if idx % 3 == 0:
        prompt_text = f"Synthetic agy prompt {idx}."
        is_giant = idx == giant_step_idx
        row: dict[str, object] = {
            "step_index": step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "created_at": _stamp(sec),
            "content": f"<USER_REQUEST>\n{prompt_text}\n</USER_REQUEST>",
        }
        if is_giant:
            row["media"] = [{"mime_type": "image/png", "inline_data": media_blob}]
        record_sent_input(
            ledger_file,
            key=f"agy-syn-{'giant' if is_giant else 'input'}-{idx}",
            min_offset=offset,
            text_sha256=text_sha256(request_body(prompt_text) or prompt_text),
            image_count=0,
            media_count=1 if is_giant else 0,
        )
        return row
    if idx % 3 == 1:
        p_row: dict[str, object] = {
            "step_index": step,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "created_at": _stamp(sec),
            "content": planner_blob if idx == giant_step_idx + 1 else f"Synthetic reply {idx}.",
            "input_tokens": 120,
            "output_tokens": 24,
        }
        if idx + 1 < params.agy_steps and (idx + 1) % 3 == 2:
            p_row["tool_calls"] = [{"name": "run_command", "args": {"CommandLine": "true"}}]
        if idx % 9 == 4:
            p_row["truncated_fields"] = ["content"]
        return p_row
    g_row: dict[str, object] = {
        "step_index": step,
        "type": "GENERIC",
        "source": "MODEL",
        "status": "DONE",
        "created_at": _stamp(sec),
        "content": f"Command exited with code 0\n\nok-{idx}\n",
        "exit_code": 0,
    }
    if idx % 15 == 2:
        g_row["truncated_fields"] = ["content"]
    return g_row


def _write_antigravity_giant_and_compacted(target: Path, params: ScaleParams) -> dict[str, object]:
    target.parent.mkdir(parents=True, exist_ok=True)
    ledger_file = inputs_path(target)
    if ledger_file.exists():
        ledger_file.unlink()
    step = sec = 0
    giant_step_idx = max(2, params.agy_steps // 2)
    checkpoint_step_idx = max(3, (params.agy_steps * 3) // 4)
    media_blob = "iVBORw0KGgo" + ("A" * params.agy_giant_media_bytes)
    planner_blob = "synthetic-planner-segment-" * (params.agy_giant_planner_bytes // 26)
    with target.open("wb") as handle:
        for idx in range(params.agy_steps):
            row = _agy_step_row(
                idx,
                step,
                sec,
                params=params,
                giant_step_idx=giant_step_idx,
                media_blob=media_blob,
                planner_blob=planner_blob,
                ledger_file=ledger_file,
                offset=handle.tell(),
            )
            _ = handle.write(_dump(row).encode("utf-8"))
            step += 1
            sec += 1
            if idx == checkpoint_step_idx:
                _ = handle.write(
                    _dump(
                        {
                            "step_index": step,
                            "type": "CHECKPOINT",
                            "source": "SYSTEM",
                            "status": "DONE",
                            "created_at": _stamp(sec),
                            "content": "Synthetic context compaction checkpoint.",
                        }
                    ).encode("utf-8")
                )
                step += 1
                sec += 1
        _write_agy_final_pair(handle, ledger_file, step, sec)

    return {
        "id": "antigravity_giant_and_compacted",
        "harness": "antigravity",
        "path": "cases/antigravity_giant_and_compacted/transcript_full.jsonl",
        "description": (
            f"Antigravity {params.agy_steps}-step transcript crossing MAX_SCAN_BYTES (4 MiB) "
            "with giant media/planner rows, truncated_fields, and CHECKPOINT compaction."
        ),
        "expected_min_turns": max(1, params.agy_steps // 6),
    }


def generate_synthetic_dataset(output_dir: Path, *, scale: Scale = "small") -> Path:
    """Write the synthetic giant-transcript dataset and ``manifest.json`` into ``output_dir``."""
    params = scale_params(scale)
    output_dir.mkdir(parents=True, exist_ok=True)
    cases = [
        _write_claude_giant_single_line(
            output_dir / "cases" / "claude_giant_single_line" / "main.jsonl", params
        ),
        _write_claude_long_multi_compaction(
            output_dir / "cases" / "claude_long_multi_compaction" / "main.jsonl", params
        ),
        _write_antigravity_giant_and_compacted(
            output_dir / "cases" / "antigravity_giant_and_compacted" / "transcript_full.jsonl",
            params,
        ),
    ]
    manifest = {"version": MANIFEST_VERSION, "cases": cases}
    manifest_path = output_dir / MANIFEST_NAME
    _ = manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def populate_timeline_v4_deep(
    conn: sqlite3.Connection,
    *,
    row_count: int = 5200,
) -> int:
    """Populate ``timeline_items`` with ``row_count`` synthetic rows for deep pagination tests."""
    store = TimelineStoreV4()
    if not conn.in_transaction:
        _ = conn.execute("BEGIN")
    for idx in range(1, row_count + 1):
        kind = (
            TimelineItemKind.USER_MESSAGE
            if idx % 4 == 1
            else TimelineItemKind.TOOL_CALL
            if idx % 4 == 2
            else TimelineItemKind.TOOL_CALL_OUTPUT
            if idx % 4 == 3
            else TimelineItemKind.ASSISTANT_MESSAGE
        )
        _ = store.append_item(
            conn,
            TimelineItemWrite(
                item_id=f"syn:{idx:06d}",
                turn_id=f"turn:{(idx - 1) // 4 + 1:05d}",
                kind=kind,
                status=TimelineItemStatus.COMPLETED,
                payload=f"Synthetic timeline item #{idx} " + ("z" * 64),
                created_at=_stamp(idx),
                meta=TimelineItemMeta(harness=Harness.CLAUDE_CODE),
            ),
        )
    conn.commit()
    return row_count


def append_claude_probe_turn(
    path: Path, session_id: str, key: str, *, offset_seconds: int = 3600
) -> int:
    """Append one minimal synthetic Claude Code turn for incremental-tail verification."""
    ts = _stamp(offset_seconds)
    u_uuid = key_uuid(key)
    rows = (
        _claude_user_row(
            session_id=session_id,
            uuid=u_uuid,
            parent_uuid=None,
            prompt_id=key_uuid(f"{key}:prompt"),
            content="Incremental probe prompt.",
            ts=ts,
        ),
        _claude_assistant_row(
            session_id=session_id,
            uuid=key_uuid(f"{key}:assistant"),
            parent_uuid=u_uuid,
            message_id="msg_inc_probe_01",
            content=[{"type": "text", "text": "Incremental probe reply."}],
            stop_reason="end_turn",
            ts=ts,
        ),
    )
    payload = "".join(_dump(row) for row in rows).encode("utf-8")
    with path.open("ab") as handle:
        _ = handle.write(payload)
    return len(payload)


def append_agy_probe_turn(
    path: Path, next_step: int, key: str, *, offset_seconds: int = 3600
) -> int:
    """Append one minimal synthetic Antigravity turn and matching input-ledger entry."""
    prompt_text = "Incremental agy probe prompt."
    ts = _stamp(offset_seconds)
    record_sent_input(
        inputs_path(path),
        key=key,
        min_offset=path.stat().st_size,
        text_sha256=text_sha256(request_body(prompt_text) or prompt_text),
        image_count=0,
        media_count=0,
    )
    rows: tuple[dict[str, object], ...] = (
        {
            "step_index": next_step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "created_at": ts,
            "content": f"<USER_REQUEST>\n{prompt_text}\n</USER_REQUEST>",
        },
        {
            "step_index": next_step + 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "created_at": ts,
            "content": "Incremental agy probe reply.",
            "input_tokens": 12,
            "output_tokens": 6,
        },
    )
    payload = "".join(_dump(row) for row in rows).encode("utf-8")
    with path.open("ab") as handle:
        _ = handle.write(payload)
    return len(payload)


@dataclass(frozen=True)
class _CliArgs:
    out: Path
    scale: Literal["small", "full"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate synthetic giant-transcript datasets.")
    _ = parser.add_argument("--out", required=True, type=Path, help="Output directory path.")
    _ = parser.add_argument(
        "--scale",
        choices=("small", "full"),
        default="small",
        help="Size preset ('small' for CI, 'full' for 30+ MiB stress).",
    )
    args = options(parser.parse_args(argv), _CliArgs)
    manifest = generate_synthetic_dataset(args.out, scale=args.scale)
    print(f"Generated synthetic dataset manifest: {manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
