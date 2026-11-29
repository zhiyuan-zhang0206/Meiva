from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.codex.transcript.rollout import parse_rollout_line
from base.lm.harness.session.evidence.entries import output_key
from base.lm.harness.session.evidence.model import (
    Indeterminate,
    InputAttempt,
    ReconciledInput,
    SegmentProof,
    VerifiedInputBinding,
    in_segment,
)
from base.lm.harness.session.evidence.record import RecordRow, read_record
from base.lm.harness.session.transcript.entries import MAIN_RECORD, Anomaly, Notice

# meiva:link base/lm/harness/docs/input-output-evidence.md


@dataclass(frozen=True, slots=True)
class CodexInputReceipt:
    turn_id: str
    item_id: str


@dataclass(frozen=True, slots=True)
class _Segment:
    output: str | None
    seal: str


def inspect_codex(
    path: Path | None,
    attempt: InputAttempt,
    *,
    max_bytes: int,
    receipt: CodexInputReceipt | None = None,
) -> ReconciledInput:
    record = read_record(path, max_bytes=max_bytes)
    if isinstance(record, Indeterminate):
        return ReconciledInput(attempt, "unknown", record)
    rows = record.rows
    threads = [_payload(row).get("id") for row in rows if row.fields.get("type") == "session_meta"]
    if not threads or any(thread != attempt.binding.session for thread in threads):
        return ReconciledInput(attempt, "unknown", Indeterminate("source_changed"))
    anchor = _input(rows, attempt.input_key)
    if anchor is None or (receipt is not None and anchor != receipt):
        return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"))
    attribution = VerifiedInputBinding("provider_key", attempt.input_key, anchor.item_id)
    segment = _segment(rows, anchor)
    if isinstance(segment, Indeterminate):
        return ReconciledInput(attempt, "in_context", segment, attribution)
    proof = SegmentProof(attempt.binding, anchor.turn_id, anchor.item_id, attribution)
    return in_segment(attempt, proof, segment.output, segment.seal)


def _payload(row: RecordRow) -> Mapping[str, object]:
    payload = row.fields.get("payload")
    return payload if is_object_dict(payload) else {}


def _item(event: Mapping[str, object]) -> Mapping[str, object]:
    item = event.get("item")
    return item if is_object_dict(item) else {}


def _input(rows: Sequence[RecordRow], key: str) -> CodexInputReceipt | None:
    found: list[CodexInputReceipt] = []
    for row in rows:
        event = _payload(row)
        if row.fields.get("type") != "event_msg" or event.get("type") != "item_completed":
            continue
        item = _item(event)
        if item.get("type") != "UserMessage" or item.get("client_id") != key:
            continue
        turn, item_id = event.get("turn_id"), item.get("id")
        if not isinstance(turn, str) or not turn or not isinstance(item_id, str) or not item_id:
            return None
        found.append(CodexInputReceipt(turn, item_id))
    return found[0] if len(found) == 1 else None


def _is_parent_start(event: Mapping[str, object], turn: str) -> bool:
    source = event.get("turn_attribution")
    return (
        event.get("root_turn_id") == turn
        and is_object_dict(source)
        and source.get("turn_id") == turn
        and source.get("root_turn_id") == turn
        and "parent_turn_id" in source
        and source["parent_turn_id"] is None
        and "turn_trigger" in source
        and source["turn_trigger"] is None
    )


@dataclass(slots=True)
class _Turn:
    started: bool = False
    input_seen: bool = False
    output: str | None = None
    seal: str | None = None
    unattributed_output: bool = False
    raw_user_seen: bool = False


def _segment(rows: Sequence[RecordRow], anchor: CodexInputReceipt) -> _Segment | Indeterminate:
    turn = _Turn()
    for row in rows:
        if not _observe(turn, row, anchor):
            return Indeterminate("ambiguous")
    if not turn.seal:
        return Indeterminate("unsealed")
    if not turn.output and turn.unattributed_output:
        return Indeterminate("ambiguous")
    return _Segment(turn.output, turn.seal)


def _observe(turn: _Turn, row: RecordRow, anchor: CodexInputReceipt) -> bool:
    payload = _payload(row)
    kind = row.fields.get("type")
    if kind == "event_msg" and payload.get("turn_id") == anchor.turn_id:
        return _turn_event(turn, row, payload, anchor)
    if not turn.started or turn.seal:
        return True
    if kind == "response_item":
        return _observe_response(turn, row, payload)
    if kind == "event_msg":
        return isinstance(payload.get("turn_id"), str) or payload.get("type") in (
            "token_count",
            "thread_settings_applied",
        )
    return kind in ("turn_context", "world_state", "token_usage_record")


def _observe_response(turn: _Turn, row: RecordRow, payload: Mapping[str, object]) -> bool:
    kind, role = payload.get("type"), payload.get("role")
    if kind == "message" and role == "user":
        if turn.input_seen or turn.raw_user_seen:
            return False
        turn.raw_user_seen = True
        entries = parse_rollout_line({**row.fields, "ordinal": row.offset}, record=MAIN_RECORD)
        return not any(isinstance(entry, (Anomaly, Notice)) for entry in entries)
    if kind in ("function_call", "custom_tool_call", "agent_message") or (
        kind == "message" and role == "assistant"
    ):
        turn.unattributed_output = True
        return True
    return kind in (
        "reasoning",
        "configuration_update",
        "additional_tools",
        "function_call_output",
        "custom_tool_call_output",
    )


def _turn_event(
    turn: _Turn, row: RecordRow, event: Mapping[str, object], anchor: CodexInputReceipt
) -> bool:
    kind = event.get("type")
    if kind == "task_started":
        if turn.started or not _is_parent_start(event, anchor.turn_id):
            return False
        turn.started = True
        return True
    if not turn.started or turn.seal:
        return False
    if kind in ("task_complete", "turn_aborted"):
        if not turn.input_seen or event.get("root_turn_id", anchor.turn_id) != anchor.turn_id:
            return False
        turn.seal = f"codex:{row.offset}"
        return True
    if kind != "item_completed" or event.get("root_turn_id", anchor.turn_id) != anchor.turn_id:
        return False
    return _turn_item(turn, row, _item(event), anchor)


def _turn_item(
    turn: _Turn, row: RecordRow, item: Mapping[str, object], anchor: CodexInputReceipt
) -> bool:
    entries = parse_rollout_line({**row.fields, "ordinal": row.offset}, record=MAIN_RECORD)
    if any(isinstance(entry, Anomaly) for entry in entries):
        return False
    if item.get("type") == "UserMessage":
        if turn.input_seen or item.get("id") != anchor.item_id:
            return False
        turn.input_seen = True
        return True
    if key := output_key(entries):
        if not turn.input_seen:
            return False
        turn.output = turn.output or key
    return True
