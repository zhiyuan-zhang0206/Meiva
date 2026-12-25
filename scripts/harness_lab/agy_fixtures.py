"""Deterministic sanitized Antigravity (`agy` 1.6.4) fixture generator and verifier.

Synthesizes matching `(stream.jsonl, record.jsonl, source.json)` bundles covering production
failure classes without calling any external backend or exposing real user content.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from base.host.boundary.options import options
from base.lm.harness.antigravity.transcript import agy_ledger
from base.lm.harness.antigravity.transcript.input_store import (
    ROW_KEY,
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    request_body,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from base.lm.harness.session.transcript.record_file import FileRow
from scripts.harness_lab.sanitize import Sanitizer, find_leaks

_STRIPPED_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def strip_agy_control_bytes(text: str) -> str:
    """Match PR #216 stripping of non-whitespace C0/DEL control bytes before hashing."""
    return _STRIPPED_CONTROL_CHARS.sub("", text)


AGY_FIXTURE_VERSION = "1.6.4"
AGY_SESSION_ID = "10000003-0000-4000-8000-000000000001"
_STAMP_BASE = "2026-01-01T00:00:{sec:02d}Z"


@dataclass(frozen=True, slots=True)
class AgyFixtureSpec:
    """One synthetic Antigravity scenario bundle with replay expectations."""

    name: str
    description: str
    prompts: tuple[str, ...]
    rows: tuple[dict[str, object], ...]
    stream_frames: tuple[dict[str, object], ...]
    expected_statuses: tuple[str, ...]
    expected_origins: tuple[str, ...] = ()
    strip_control_bytes: bool = False
    writer_alive: bool = False
    corrupt_tail_line: str | None = None
    unterminated_tail_prefix: str | None = None
    expect_display_split: bool = False


def _user_row(step: int, sec: int, text: str) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "created_at": _STAMP_BASE.format(sec=sec),
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }


def _planner_row(
    step: int,
    sec: int,
    *,
    content: str = "",
    status: str = "DONE",
    thinking: str | None = None,
    tool_calls: list[dict[str, object]] | None = None,
    error: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "step_index": step,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": status,
        "created_at": _STAMP_BASE.format(sec=sec),
        "content": content,
        "input_tokens": 120,
        "output_tokens": 24,
        "cache_read_tokens": 40,
    }
    if thinking is not None:
        row["thinking"] = thinking
    if tool_calls is not None:
        row["tool_calls"] = tool_calls
    if error is not None:
        row["error"] = error
    return row


def _generic_row(
    step: int,
    sec: int,
    content: str,
    *,
    status: str = "DONE",
    exit_code: int | None = 0,
) -> dict[str, object]:
    row: dict[str, object] = {
        "step_index": step,
        "type": "GENERIC",
        "source": "MODEL",
        "status": status,
        "created_at": _STAMP_BASE.format(sec=sec),
        "content": content,
    }
    if exit_code is not None:
        row["exit_code"] = exit_code
    return row


def _error_row(step: int, sec: int, message: str, *, status: str = "DONE") -> dict[str, object]:
    return {
        "step_index": step,
        "type": "ERROR_MESSAGE",
        "source": "SYSTEM",
        "status": status,
        "created_at": _STAMP_BASE.format(sec=sec),
        "error": message,
    }


def _system_notice_row(step: int, sec: int, sender: str, content: str) -> dict[str, object]:
    stamp = _STAMP_BASE.format(sec=sec)
    return {
        "step_index": step,
        "type": "SYSTEM_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "created_at": stamp,
        "content": (
            "<SYSTEM_MESSAGE>\n"
            f"[Message] timestamp={stamp} sender={sender} priority=normal content={content}\n"
            "</SYSTEM_MESSAGE>"
        ),
    }


def _acp_chunk(t: float, text: str) -> dict[str, object]:
    return {
        "t": t,
        "method": "session/update",
        "params": {
            "sessionId": "$session",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    }


def _acp_tool_call(t: float, call_id: str, name: str, args: dict[str, object]) -> dict[str, object]:
    return {
        "t": t,
        "method": "session/update",
        "params": {
            "sessionId": "$session",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "name": name,
                "rawInput": args,
                "status": "in_progress",
            },
        },
    }


def _acp_tool_update(
    t: float, call_id: str, name: str, args: dict[str, object], output: str, *, failed: bool = False
) -> dict[str, object]:
    return {
        "t": t,
        "method": "session/update",
        "params": {
            "sessionId": "$session",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": call_id,
                "name": name,
                "rawInput": args,
                "status": "failed" if failed else "completed",
                "rawOutput": {"output": output, "exit_code": 1 if failed else 0},
            },
        },
    }


def _acp_usage(t: float, stop_reason: str = "end_turn") -> dict[str, object]:
    return {
        "t": t,
        "result": {
            "stopReason": stop_reason,
            "usage": {
                "inputTokens": 120,
                "outputTokens": 24,
                "cachedReadTokens": 40,
                "cachedWriteTokens": 0,
                "thoughtTokens": 6,
                "totalTokens": 184,
            },
        },
        "id": 4,
    }


def _build_transient_retry() -> AgyFixtureSpec:
    prompt = "Run transient retry probe."
    reply = "MEIVA_DISPLAY_TO_USER\nRecovered after transient error."
    return AgyFixtureSpec(
        name="transient_error_retry_recover",
        description="PR #239: ERROR_MESSAGE and failed PLANNER_RESPONSE recover on DONE retry.",
        prompts=(prompt,),
        rows=(
            _user_row(0, 1, prompt),
            _planner_row(1, 2, status="ERROR"),
            _error_row(
                2, 3, "API error (attempt 1): stream idle timeout: context deadline exceeded"
            ),
            _planner_row(3, 4, content=reply, thinking="Retrying succeeded cleanly."),
        ),
        stream_frames=(_acp_chunk(4.0, reply), _acp_usage(5.0)),
        expected_statuses=("completed",),
        expected_origins=("input",),
    )


def _build_terminal_blank_failure() -> AgyFixtureSpec:
    prompt = "Trigger blank terminal planner failure."
    return AgyFixtureSpec(
        name="terminal_planner_failure_blank_error",
        description="PR #225: terminal PLANNER_RESPONSE(status=FAILED) without error text.",
        prompts=(prompt,),
        rows=(_user_row(0, 1, prompt), _planner_row(1, 2, status="FAILED")),
        stream_frames=(_acp_usage(2.0, stop_reason="end_turn"),),
        expected_statuses=("failed",),
        expected_origins=("input",),
        writer_alive=False,
    )


def _build_exhausted_retries() -> AgyFixtureSpec:
    p1 = "First prompt hits exhausted retries."
    p2 = "Second prompt succeeds after failure."
    reply2 = "MEIVA_DISPLAY_TO_USER\nSecond turn completed."
    return AgyFixtureSpec(
        name="terminal_error_exhausted_retries",
        description="PR #239 + #225: attempts 1..8 flush latest error when next input starts.",
        prompts=(p1, p2),
        rows=(
            _user_row(0, 1, p1),
            _error_row(1, 2, "API error (attempt 1): connection reset"),
            _error_row(2, 3, "API error (attempt 2): connection reset"),
            _error_row(3, 4, "API error (attempt 8): connection reset exhausted"),
            _user_row(4, 5, p2),
            _planner_row(5, 6, content=reply2),
        ),
        stream_frames=(_acp_chunk(6.0, reply2), _acp_usage(7.0)),
        expected_statuses=("failed", "completed"),
        expected_origins=("input", "input"),
    )


def _build_subagent_timer_crash_tail() -> AgyFixtureSpec:
    prompt = "Launch nested subagent and background check."
    sub_args: dict[str, object] = {"TypeName": "research", "Role": "Check", "Prompt": "Verify."}
    cmd_args: dict[str, object] = {"CommandLine": "sleep 5", "WaitMsBeforeAsync": 500}
    bg_task = f"antigravity/{AGY_SESSION_ID}/task-2"
    bg_launch = (
        f"Created At: {_STAMP_BASE.format(sec=3)}\n"
        f"Tool is running as a background task with task id: {bg_task}\n"
    )
    timer_content = f'Task id "{bg_task}" finished with result: Command exited with code 0.\n'
    done_reply = "MEIVA_DISPLAY_TO_USER\nSubagent finished before crash."
    bg_reply = "MEIVA_DISPLAY_TO_USER\nBackground task completed."
    return AgyFixtureSpec(
        name="subagent_timer_crash_tail",
        description="Nested invoke_subagent + background task + timer wake + incomplete tail.",
        prompts=(prompt,),
        rows=(
            _user_row(0, 1, prompt),
            _planner_row(1, 2, tool_calls=[{"name": "invoke_subagent", "args": sub_args}]),
            _generic_row(2, 3, bg_launch, status="RUNNING", exit_code=None),
            _planner_row(3, 4, content=done_reply),
            _system_notice_row(4, 5, bg_task, timer_content),
            _planner_row(5, 6, tool_calls=[{"name": "run_command", "args": cmd_args}]),
            _generic_row(6, 7, "Command exited with code 0.\n\ndone\n", status="DONE", exit_code=0),
            _planner_row(7, 8, content=bg_reply),
            _system_notice_row(8, 9, bg_task, "Scheduled wake fired."),
            _planner_row(9, 10, status="GENERATING", content="partial crash tail"),
        ),
        stream_frames=(
            _acp_tool_call(2.0, "call_sub_1", "invoke_subagent", sub_args),
            _acp_tool_update(3.0, "call_sub_1", "invoke_subagent", sub_args, bg_launch),
            _acp_chunk(4.0, done_reply),
            _acp_usage(5.0),
        ),
        expected_statuses=("completed", "completed"),
        expected_origins=("input", "harness"),
        writer_alive=False,
    )


def _build_corrupt_tail_recovery() -> AgyFixtureSpec:
    p1 = "Run first turn before corrupt tail."
    p2 = "Continue cleanly after restart."
    r1 = "MEIVA_DISPLAY_TO_USER\nTurn one persisted."
    r2 = "MEIVA_DISPLAY_TO_USER\nTurn two recovered after corrupt line."
    return AgyFixtureSpec(
        name="corrupt_final_jsonl_restart_recovery",
        description="Skips corrupt JSONL line and recovers clean continuation turn on restart.",
        prompts=(p1, p2),
        rows=(
            _user_row(0, 1, p1),
            _planner_row(1, 2, content=r1),
            _user_row(2, 4, p2),
            _planner_row(3, 5, content=r2),
        ),
        stream_frames=(_acp_chunk(2.0, r1), _acp_chunk(5.0, r2), _acp_usage(6.0)),
        expected_statuses=("completed", "completed"),
        expected_origins=("input", "input"),
        corrupt_tail_line='{"step_index":99,"type":"PLANNER_RESPONSE","content":"half',
        unterminated_tail_prefix='{"step_index":100,"type":"PLANNER_RESPONSE","truncated":true',
    )


def _build_control_char_roundtrip() -> AgyFixtureSpec:
    raw_prompt = "Check control\x08\x08char\x07handling."
    recorded_prompt = strip_agy_control_bytes(raw_prompt)
    reply = "MEIVA_DISPLAY_TO_USER\nControl-byte prompt matched ledger."
    return AgyFixtureSpec(
        name="control_char_prompt_roundtrip",
        description="PR #216: strips C0/DEL control bytes before hashing so input stays bound.",
        prompts=(raw_prompt,),
        rows=(_user_row(0, 1, recorded_prompt), _planner_row(1, 2, content=reply)),
        stream_frames=(_acp_chunk(2.0, reply), _acp_usage(3.0)),
        expected_statuses=("completed",),
        expected_origins=("input",),
        strip_control_bytes=True,
    )


def _build_visibility_and_wake_filter() -> AgyFixtureSpec:
    prompt = "Emit hidden and displayed blocks, then receive wakes."
    hidden = "MEIVA_HIDE_FROM_USER\nInternal reasoning note."
    shown = "MEIVA_DISPLAY_TO_USER\nVisible user answer."
    bg_task = f"antigravity/{AGY_SESSION_ID}/task-9"
    wake_reply = "MEIVA_DISPLAY_TO_USER\nHandled background wake."
    return AgyFixtureSpec(
        name="visibility_split_and_non_human_wake",
        description="Splits hidden vs displayed blocks and filters sender=system notices.",
        prompts=(prompt,),
        rows=(
            _user_row(0, 1, prompt),
            _planner_row(
                1,
                2,
                content=hidden,
                tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo ok"}}],
            ),
            _generic_row(2, 3, "Command exited with code 0.\n\nok\n"),
            _planner_row(3, 4, content=shown),
            _system_notice_row(4, 5, "system", "Internal reminder ignored."),
            _system_notice_row(
                5,
                6,
                bg_task,
                f'Task id "{bg_task}" finished with result: Command exited with code 0.\n',
            ),
            _planner_row(6, 7, content=wake_reply),
        ),
        stream_frames=(
            _acp_chunk(2.0, hidden),
            _acp_tool_call(2.5, "call_vis_1", "run_command", {"CommandLine": "echo ok"}),
            _acp_tool_update(
                3.0,
                "call_vis_1",
                "run_command",
                {"CommandLine": "echo ok"},
                "Command exited with code 0.\n\nok\n",
            ),
            _acp_chunk(4.0, shown),
            _acp_usage(5.0),
        ),
        expected_statuses=("completed", "completed"),
        expected_origins=("input", "harness"),
        expect_display_split=True,
    )


AGY_SCENARIOS: dict[str, AgyFixtureSpec] = {
    spec.name: spec
    for spec in (
        _build_transient_retry(),
        _build_terminal_blank_failure(),
        _build_exhausted_retries(),
        _build_subagent_timer_crash_tail(),
        _build_corrupt_tail_recovery(),
        _build_control_char_roundtrip(),
        _build_visibility_and_wake_filter(),
    )
}


def render_agy_fixture(spec: AgyFixtureSpec) -> tuple[str, str, dict[str, object]]:
    """Serialize and sanitize one Antigravity fixture into `(stream_jsonl, record_jsonl, meta)`."""
    sanitizer = Sanitizer()
    raw_stream = (
        "\n".join(json.dumps(frame, ensure_ascii=False) for frame in spec.stream_frames) + "\n"
    )
    record_rows = [{"t": float(idx + 1), "row": row} for idx, row in enumerate(spec.rows)]
    raw_record = "\n".join(json.dumps(entry, ensure_ascii=False) for entry in record_rows) + "\n"
    stream_jsonl = sanitizer.sanitize_jsonl(raw_stream)
    record_jsonl = sanitizer.sanitize_jsonl(raw_record)
    leaks = find_leaks(
        stream_jsonl + record_jsonl, ("/Users/", "sk-ant-", "sk-proj-", "sk-openai-", "Bearer ")
    )
    if leaks:
        raise RuntimeError(f"Sanitized Antigravity fixture {spec.name!r} leaked: {leaks}")
    meta: dict[str, object] = {
        "provider": "antigravity",
        "cli": AGY_FIXTURE_VERSION,
        "scenario": spec.name,
        "description": spec.description,
        "prompts": list(spec.prompts),
        "expected_statuses": list(spec.expected_statuses),
        "expected_origins": list(spec.expected_origins),
        "strip_control_bytes": spec.strip_control_bytes,
        "writer_alive": spec.writer_alive,
        "corrupt_tail_line": spec.corrupt_tail_line,
        "unterminated_tail_prefix": spec.unterminated_tail_prefix,
        "expect_display_split": spec.expect_display_split,
        "origin": "synthetic deterministic Antigravity transcript fixture",
    }
    return stream_jsonl, record_jsonl, meta


def write_agy_fixture(name: str, output_dir: Path) -> Path:
    """Write one sanitized Antigravity fixture bundle under `output_dir / name`."""
    spec = AGY_SCENARIOS[name]
    stream_jsonl, record_jsonl, meta = render_agy_fixture(spec)
    dest = output_dir / name
    dest.mkdir(parents=True, exist_ok=True)
    _ = (dest / "stream.jsonl").write_text(stream_jsonl, encoding="utf-8")
    _ = (dest / "record.jsonl").write_text(record_jsonl, encoding="utf-8")
    _ = (dest / "source.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return dest


def materialize_agy_session(
    agy_home: Path,
    session_id: str,
    rows: list[Mapping[str, object]],
    op_ids: list[str],
    *,
    raw_prompts: list[str] | None = None,
    strip_control_bytes: bool = False,
    corrupt_after_index: int | None = None,
    corrupt_tail_line: str | None = None,
    unterminated_tail_prefix: str | None = None,
) -> Path:
    """Write `transcript_full.jsonl` and matching `meiva-inputs.jsonl` for replay tests."""
    full_path = transcript_paths(session_id, home=agy_home)[0]
    full_path.parent.mkdir(parents=True, exist_ok=True)
    chunks: list[bytes] = []
    offsets: list[int] = []
    cursor = 0
    for idx, row in enumerate(rows):
        if corrupt_tail_line is not None and corrupt_after_index == idx:
            bad = (corrupt_tail_line + "\n").encode("utf-8")
            chunks.append(bad)
            cursor += len(bad)
        encoded = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        offsets.append(cursor)
        chunks.append(encoded)
        cursor += len(encoded)
    if unterminated_tail_prefix is not None:
        chunks.append(unterminated_tail_prefix.encode("utf-8"))
    _ = full_path.write_bytes(b"".join(chunks))

    ledger = inputs_path(full_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    user_indices = [idx for idx, row in enumerate(rows) if row.get("type") == "USER_INPUT"]
    for pos, (row_idx, op_id) in enumerate(zip(user_indices, op_ids, strict=True)):
        row = rows[row_idx]
        if raw_prompts is not None and strip_control_bytes:
            sent_text = strip_agy_control_bytes(raw_prompts[pos])
        else:
            body = request_body(str(row["content"]))
            if body is None:
                raise ValueError(f"USER_INPUT row {row_idx} is missing a <USER_REQUEST> body")
            sent_text = body
        offset = offsets[row_idx]
        record_sent_input(
            ledger, key=op_id, min_offset=0, text_sha256=text_sha256(sent_text), image_count=0
        )
        record_bound_inputs(ledger, {offset: BoundInput(op_id, offset, input_row_digest(row))})
    return full_path


def verify_agy_fixture(name: str) -> tuple[str, ...]:
    """Fold a fixture through `agy_ledger` and return observed turn statuses."""
    spec = AGY_SCENARIOS[name]
    file_rows: list[FileRow] = []
    offset = 0
    input_keys: list[str] = []
    for idx, raw_row in enumerate(spec.rows):
        row = dict(raw_row)
        if row.get("type") == "USER_INPUT":
            key = f"agy-op-{idx}"
            row[ROW_KEY] = key
            input_keys.append(key)
        encoded = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        end = offset + len(encoded)
        file_rows.append(FileRow(offset=offset, end=end, row=row))
        offset = end
    turns = agy_ledger(file_rows, input_keys)
    return tuple(turn.turn.status.value for turn in turns)


@dataclass(frozen=True)
class _CliArgs:
    scenario: str | None
    all: bool
    output: Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate sanitized Antigravity golden fixtures.")
    _ = parser.add_argument("--scenario", choices=sorted(AGY_SCENARIOS), default=None)
    _ = parser.add_argument("--all", action="store_true", help="Write all built-in fixtures.")
    _ = parser.add_argument("--output", type=Path, required=True, help="Target fixture root dir.")
    args = options(parser.parse_args(argv), _CliArgs)
    if args.all:
        names = sorted(AGY_SCENARIOS)
    elif args.scenario is not None:
        names = [args.scenario]
    else:
        parser.error("Provide --scenario or --all")
    written = [str(write_agy_fixture(name, args.output)) for name in names]
    print(json.dumps({"written": written, "count": len(written)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
