"""Pure deterministic JSONL row builders for synthetic giant transcripts.

Emits serialized JSONL lines with zero disk, SQLite, or clock I/O so synthetic dataset
generation stays streaming and byte-for-byte deterministic.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from base.lm.harness.claude.delivery import key_uuid

BASE_TIME = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
CLAUDE_VERSION = "2.1.322"


def _uid(namespace: int, seq: int) -> str:
    return f"{namespace:08x}-0000-4000-8000-{seq:012x}"


LONG_SESSION_ID = _uid(0xC2000001, 1)
CLAUDE_SUBAGENT_META_JSON = (
    json.dumps(
        {
            "description": "Synthetic giant sub-agent",
            "agentType": "general-purpose",
            "finished": True,
            "requestShape": "background",
        },
        indent=2,
    )
    + "\n"
)


@dataclass(frozen=True, slots=True)
class _RowContext:
    session_id: str
    ts: str
    is_sidechain: bool = False
    agent_id: str | None = None


def stamp(seconds: int) -> str:
    """Return a deterministic ISO-8601 UTC timestamp offset from ``BASE_TIME``."""
    return (BASE_TIME + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def dump_row(row: dict[str, object]) -> str:
    """Serialize one JSONL row with compact separators and a trailing newline."""
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n"


def _claude_user_row(
    ctx: _RowContext,
    *,
    uuid: str,
    parent_uuid: str | None,
    prompt_id: str,
    content: object,
) -> dict[str, object]:
    row: dict[str, object] = {
        "parentUuid": parent_uuid,
        "isSidechain": ctx.is_sidechain,
        "promptId": prompt_id,
        "type": "user",
        "message": {"role": "user", "content": content},
        "uuid": uuid,
        "timestamp": ctx.ts,
        "cwd": "/synthetic/workspace",
        "sessionId": ctx.session_id,
        "version": CLAUDE_VERSION,
    }
    if ctx.agent_id is not None:
        row["agentId"] = ctx.agent_id
    return row


def _claude_assistant_row(
    ctx: _RowContext,
    *,
    uuid: str,
    parent_uuid: str,
    message_id: str,
    content: list[dict[str, object]],
    stop_reason: str,
) -> dict[str, object]:
    row: dict[str, object] = {
        "parentUuid": parent_uuid,
        "isSidechain": ctx.is_sidechain,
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
        "timestamp": ctx.ts,
        "cwd": "/synthetic/workspace",
        "sessionId": ctx.session_id,
        "version": CLAUDE_VERSION,
    }
    if ctx.agent_id is not None:
        row["agentId"] = ctx.agent_id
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
        "version": CLAUDE_VERSION,
    }


def iter_claude_giant_single_line_lines(giant_line_bytes: int) -> Iterator[str]:
    """Yield JSONL lines for a 3-turn Claude session with one giant base64 ``tool_result`` line."""
    session_id = _uid(0xC1000001, 1)
    seq = 1
    parent: str | None = None

    # Turn 1: normal turn before giant line.
    u1 = key_uuid("syn-giant-input-1")
    p1 = _uid(0xC1000002, seq)
    yield dump_row(
        _claude_user_row(
            _RowContext(session_id=session_id, ts=stamp(seq)),
            uuid=u1,
            parent_uuid=parent,
            prompt_id=p1,
            content="Baseline prompt before giant single-line row.",
        )
    )
    seq += 1
    a1 = _uid(0xC1000003, seq)
    yield dump_row(
        _claude_assistant_row(
            _RowContext(session_id=session_id, ts=stamp(seq)),
            uuid=a1,
            parent_uuid=u1,
            message_id="msg_syn_giant_01",
            content=[{"type": "text", "text": "Baseline reply before giant line."}],
            stop_reason="end_turn",
        )
    )
    parent = a1
    seq += 1

    # Turn 2: contains a single 8.5-10 MiB JSONL line (base64 image + massive tool output).
    u2 = key_uuid("syn-giant-input-2")
    p2 = _uid(0xC1000002, seq)
    yield dump_row(
        _claude_user_row(
            _RowContext(session_id=session_id, ts=stamp(seq)),
            uuid=u2,
            parent_uuid=parent,
            prompt_id=p2,
            content="Inspect the giant synthetic screenshot.",
        )
    )
    seq += 1
    call_id = "toolu_syn_giant_01"
    a2_call = _uid(0xC1000003, seq)
    yield dump_row(
        _claude_assistant_row(
            _RowContext(session_id=session_id, ts=stamp(seq)),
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
        )
    )
    seq += 1
    giant_uuid = _uid(0xC1000004, seq)
    giant_payload = "QUJD" * (giant_line_bytes // 4)
    yield dump_row(
        _claude_user_row(
            _RowContext(session_id=session_id, ts=stamp(seq)),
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
        )
    )
    seq += 1
    a2_end = _uid(0xC1000003, seq)
    yield dump_row(
        _claude_assistant_row(
            _RowContext(session_id=session_id, ts=stamp(seq)),
            uuid=a2_end,
            parent_uuid=giant_uuid,
            message_id="msg_syn_giant_03",
            content=[{"type": "text", "text": "Processed giant screenshot row."}],
            stop_reason="end_turn",
        )
    )
    parent = a2_end
    seq += 1

    # Turn 3: normal turn after giant line.
    u3 = key_uuid("syn-giant-input-3")
    p3 = _uid(0xC1000002, seq)
    yield dump_row(
        _claude_user_row(
            _RowContext(session_id=session_id, ts=stamp(seq)),
            uuid=u3,
            parent_uuid=parent,
            prompt_id=p3,
            content="Follow-up prompt after giant line.",
        )
    )
    seq += 1
    a3 = _uid(0xC1000003, seq)
    yield dump_row(
        _claude_assistant_row(
            _RowContext(session_id=session_id, ts=stamp(seq)),
            uuid=a3,
            parent_uuid=u3,
            message_id="msg_syn_giant_04",
            content=[{"type": "text", "text": "Follow-up reply after giant line."}],
            stop_reason="end_turn",
        )
    )


def iter_claude_subagent_lines(
    *, session_id: str, agent_id: str, target_bytes: int
) -> Iterator[str]:
    """Yield sidechain JSONL lines until at least ``target_bytes`` have been emitted."""
    chunk_text = "x" * (64 * 1024)
    written = 0
    seq = 1
    parent: str | None = None

    u0 = _uid(0xC2500001, seq)
    line = dump_row(
        _claude_user_row(
            _RowContext(session_id=session_id, ts=stamp(seq), is_sidechain=True, agent_id=agent_id),
            uuid=u0,
            parent_uuid=parent,
            prompt_id=_uid(0xC2500002, seq),
            content="Run synthetic sub-agent batch.",
        )
    )
    yield line
    written += len(line.encode("utf-8"))
    parent = u0
    seq += 1

    while written < target_bytes:
        call_id = f"toolu_sub_{seq:06d}"
        a_uuid = _uid(0xC2500003, seq)
        a_line = dump_row(
            _claude_assistant_row(
                _RowContext(
                    session_id=session_id, ts=stamp(seq), is_sidechain=True, agent_id=agent_id
                ),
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
            )
        )
        yield a_line
        written += len(a_line.encode("utf-8"))
        seq += 1

        r_uuid = _uid(0xC2500004, seq)
        r_line = dump_row(
            _claude_user_row(
                _RowContext(
                    session_id=session_id, ts=stamp(seq), is_sidechain=True, agent_id=agent_id
                ),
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
            )
        )
        yield r_line
        written += len(r_line.encode("utf-8"))
        parent = r_uuid
        seq += 1

    final_uuid = _uid(0xC2500003, seq)
    yield dump_row(
        _claude_assistant_row(
            _RowContext(session_id=session_id, ts=stamp(seq), is_sidechain=True, agent_id=agent_id),
            uuid=final_uuid,
            parent_uuid=parent,
            message_id=f"msg_sub_{seq:06d}",
            content=[{"type": "text", "text": "Synthetic sub-agent finished."}],
            stop_reason="end_turn",
        )
    )


def iter_claude_long_multi_compaction_lines(
    *, session_id: str, long_turns: int, compactions: int, large_tool_bytes: int
) -> Iterator[str]:
    """Yield JSONL lines for a multi-turn Claude session with consecutive compact boundaries."""
    large_blob = "output-line-" * (large_tool_bytes // 12)
    seq = 1
    parent: str | None = None
    compact_after = max(1, long_turns // 3)
    for turn in range(1, long_turns + 1):
        u_uuid = key_uuid(f"syn-long-input-{turn}")
        prompt_id = _uid(0xC2000002, turn)
        yield dump_row(
            _claude_user_row(
                _RowContext(session_id=session_id, ts=stamp(seq)),
                uuid=u_uuid,
                parent_uuid=parent,
                prompt_id=prompt_id,
                content=f"Synthetic turn {turn}.",
            )
        )
        seq += 1
        if turn % 5 == 0:
            call_id = f"toolu_long_{turn:05d}"
            a_call = _uid(0xC2000003, seq)
            yield dump_row(
                _claude_assistant_row(
                    _RowContext(session_id=session_id, ts=stamp(seq)),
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
                )
            )
            seq += 1
            r_uuid = _uid(0xC2000004, seq)
            yield dump_row(
                _claude_user_row(
                    _RowContext(session_id=session_id, ts=stamp(seq)),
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
                )
            )
            seq += 1
            prev_uuid = r_uuid
        else:
            prev_uuid = u_uuid

        a_end = _uid(0xC2000003, seq)
        yield dump_row(
            _claude_assistant_row(
                _RowContext(session_id=session_id, ts=stamp(seq)),
                uuid=a_end,
                parent_uuid=prev_uuid,
                message_id=f"msg_long_{turn:05d}_b",
                content=[{"type": "text", "text": f"Synthetic reply {turn}."}],
                stop_reason="end_turn",
            )
        )
        parent = a_end
        seq += 1

        # Six consecutive compact_boundary compactions with compact summary rows.
        if turn == compact_after:
            for c_idx in range(1, compactions + 1):
                c_uuid = _uid(0xC2000005, c_idx)
                yield dump_row(
                    _claude_compact_boundary(
                        session_id=session_id,
                        uuid=c_uuid,
                        logical_parent=parent,
                        ts=stamp(seq),
                    )
                )
                seq += 1
                sum_uuid = _uid(0xC2000006, c_idx)
                sum_row = _claude_user_row(
                    _RowContext(session_id=session_id, ts=stamp(seq)),
                    uuid=sum_uuid,
                    parent_uuid=c_uuid,
                    prompt_id=_uid(0xC2000007, c_idx),
                    content=f"Synthetic summary {c_idx}.",
                )
                sum_row["isVisibleInTranscriptOnly"] = True
                sum_row["isCompactSummary"] = True
                yield dump_row(sum_row)
                parent = sum_uuid
                seq += 1


def claude_probe_turn_lines(
    session_id: str, key: str, *, offset_seconds: int = 3600
) -> tuple[str, str]:
    """Return the two serialized JSONL lines for an incremental Claude Code probe turn."""
    ctx = _RowContext(session_id=session_id, ts=stamp(offset_seconds))
    u_uuid = key_uuid(key)
    return (
        dump_row(
            _claude_user_row(
                ctx,
                uuid=u_uuid,
                parent_uuid=None,
                prompt_id=key_uuid(f"{key}:prompt"),
                content="Incremental probe prompt.",
            )
        ),
        dump_row(
            _claude_assistant_row(
                ctx,
                uuid=key_uuid(f"{key}:assistant"),
                parent_uuid=u_uuid,
                message_id="msg_inc_probe_01",
                content=[{"type": "text", "text": "Incremental probe reply."}],
                stop_reason="end_turn",
            )
        ),
    )
