from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.codex.transcript.rollout import parse_rollout_line, user_response_mirrors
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
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    Anomaly,
    Notice,
)
from base.lm.system_note import window_note_key

# meiva:link base/lm/harness/docs/input-output-evidence.md


_HARNESS_PROVENANCE = {"provenance": {"type": "harness", "hook": False}}
_COLLABORATION_PROVENANCE = {"provenance": {"type": "tool", "namespace": "collaboration"}}
_CONTEXT_FIELDS: dict[str, tuple[str, Mapping[str, object]]] = {
    "model.base_instructions": ("developer", _HARNESS_PROVENANCE),
    "generic.developer_instructions": (
        "developer",
        {"provenance": {"type": "developer_instructions", "from_additional_requirements": False}},
    ),
    "host_skills.instructions": ("developer", {"provenance": {"type": "skills"}}),
    "tools.incremental_update": ("developer", _HARNESS_PROVENANCE),
    "tools.removed_definition": ("developer", _HARNESS_PROVENANCE),
    "permissions.instructions": ("developer", _HARNESS_PROVENANCE),
    "collaboration_mode.instructions": ("developer", _HARNESS_PROVENANCE),
    "plugins.recommendations": ("developer", _HARNESS_PROVENANCE),
    "multi_agent.role_instructions": ("developer", _COLLABORATION_PROVENANCE),
    "multi_agent.mode_instructions": ("developer", _COLLABORATION_PROVENANCE),
    "agents_md.instructions": ("user", {"provenance": {"type": "agents_md"}}),
    "environments.environment_context": ("user", _HARNESS_PROVENANCE),
}
_CONTEXT_KINDS = tuple(_CONTEXT_FIELDS)
# meiva:link base/lm/harness/docs/host-turn.md
# Developer rows never reach this list: `_observe_response` ignores them. The developer kinds stay
# in `_CONTEXT_FIELDS` so a user row that carries one is still refused.
_CONTEXT_SHAPES = (
    ("environments.environment_context",),
    ("agents_md.instructions", "environments.environment_context"),
)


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
    compressed = path is not None and path.name.endswith(".jsonl.zst")
    record = read_record(path, max_bytes=max_bytes, compressed=compressed)
    if isinstance(record, Indeterminate):
        return ReconciledInput(attempt, "unknown", record)
    return inspect_codex_rows(record.rows, attempt, receipt=receipt)


def inspect_codex_rows(
    rows: Sequence[RecordRow],
    attempt: InputAttempt,
    *,
    receipt: CodexInputReceipt | None = None,
    allow_empty_completion: bool = False,
    steered: tuple[str, ...] = (),
) -> ReconciledInput:
    if not any(row.fields.get("type") == "session_meta" for row in rows) or not all(
        rollout_row_matches_thread(row.fields, attempt.binding.session) for row in rows
    ):
        return ReconciledInput(attempt, "unknown", Indeterminate("source_changed"))
    matched = _input(rows, attempt.input_key)
    if matched is None or (receipt is not None and matched[0] != receipt):
        return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"))
    anchor, submitted = matched
    joined = _steered_inputs(rows, steered, anchor.turn_id, submitted.offset)
    if joined is None:
        return ReconciledInput(attempt, "unknown", Indeterminate("ambiguous"))
    rows = tuple(row for row in rows if _contributes_evidence(row))
    attribution = VerifiedInputBinding("provider_key", attempt.input_key, anchor.item_id)
    empty_mirror = (
        _explicit_empty_mirror(rows, anchor, attempt.binding.session)
        if allow_empty_completion
        else None
    )
    segment = _segment(
        rows,
        anchor,
        _item(_payload(submitted)),
        empty_mirror,
        allow_empty_completion=allow_empty_completion,
        steered=joined,
    )
    if isinstance(segment, Indeterminate):
        return ReconciledInput(attempt, "in_context", segment, attribution)
    proof = SegmentProof(attempt.binding, anchor.turn_id, anchor.item_id, attribution)
    return in_segment(attempt, proof, segment.output, segment.seal)


def _steered_inputs(
    rows: Sequence[RecordRow], keys: tuple[str, ...], turn: str, after: int
) -> tuple[Mapping[str, object], ...] | None:
    items: list[Mapping[str, object]] = []
    for key in keys:
        match = _input(rows, key)
        if match is None or match[0].turn_id != turn or match[1].offset <= after:
            return None
        row = match[1]
        items.append(_item(_payload(row)))
        after = row.offset
    return tuple(items)


def rollout_row_matches_thread(row: Mapping[str, object], thread: str) -> bool:
    payload = _row_payload(row)
    return payload.get("thread_id", thread) == thread and (
        row.get("type") != "session_meta" or payload.get("id") == thread
    )


def codex_input_timestamp(rows: Sequence[RecordRow], input_key: str, turn_id: str) -> str | None:
    matched = _input(rows, input_key)
    if matched is None or matched[0].turn_id != turn_id:
        return None
    raw = matched[1].fields.get("timestamp")
    return raw if isinstance(raw, str) else None


def _payload(row: RecordRow) -> Mapping[str, object]:
    return _row_payload(row.fields)


def _row_payload(row: Mapping[str, object]) -> Mapping[str, object]:
    payload = row.get("payload")
    return payload if is_object_dict(payload) else {}


def _item(event: Mapping[str, object]) -> Mapping[str, object]:
    item = event.get("item")
    return item if is_object_dict(item) else {}


def rollout_event_is_causal(event: Mapping[str, object]) -> bool:
    return event.get("type") in ("task_started", "task_complete", "turn_aborted", "item_completed")


def _contributes_evidence(row: RecordRow) -> bool:
    match row.fields.get("type"):
        case "event_msg":
            return rollout_event_is_causal(_payload(row))
        case "response_item":
            return _payload(row).get("type") in (
                "message",
                "agent_message",
                "function_call",
                "function_call_output",
                "custom_tool_call",
                "custom_tool_call_output",
            )
        case kind:
            return kind == "compacted" or not isinstance(kind, str) or not kind


def _input(rows: Sequence[RecordRow], key: str) -> tuple[CodexInputReceipt, RecordRow] | None:
    found: tuple[CodexInputReceipt, RecordRow] | None = None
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
        receipt = CodexInputReceipt(turn, item_id)
        if found is None:
            found = receipt, row
        elif receipt != found[0] or item != _item(_payload(found[1])):
            return None
    return found


def rollout_parent_start(event: Mapping[str, object], turn: str) -> bool:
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


def _empty_task_complete(row: RecordRow, turn: str) -> bool:
    event = _payload(row)
    started, completed, duration = (
        event.get("started_at"),
        event.get("completed_at"),
        event.get("duration_ms"),
    )
    return (
        row.fields.get("type") == "event_msg"
        and set(event) - {"thread_id"}
        == {
            "type",
            "turn_id",
            "root_turn_id",
            "started_at",
            "completed_at",
            "duration_ms",
            "last_agent_message",
        }
        and event.get("type") == "task_complete"
        and event.get("turn_id") == event.get("root_turn_id") == turn
        and event.get("last_agent_message") is None
        and type(started) is int
        and type(completed) is int
        and 0 < started <= completed
        and type(duration) is int
        and duration >= 0
    )


def _empty_final_mirror(row: RecordRow, item_id: str, turn: str) -> bool:
    payload = _payload(row)
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    if not is_object_dict(metadata):
        return False
    created = metadata.get("create_time")
    if (
        not isinstance(created, (int, float))
        or isinstance(created, bool)
        or not 0 < created < float("inf")
    ):
        return False
    return row.fields.get("type") == "response_item" and {
        key: value for key, value in payload.items() if key != "thread_id"
    } == {
        "type": "message",
        "role": "assistant",
        "id": item_id,
        "phase": "final_answer",
        "status": "completed",
        "content": [{"type": "output_text", "text": "", "annotations": [], "logprobs": []}],
        "internal_chat_message_metadata_passthrough": {
            "turn_id": turn,
            "create_time": created,
            "content_item_kinds": ["unknown"],
        },
    }


def _explicit_empty_mirror(
    rows: Sequence[RecordRow], anchor: CodexInputReceipt, thread: str
) -> int | None:
    if not _empty_task_complete(rows[-1], anchor.turn_id):
        return None
    match: int | None = None
    for row, mirror in pairwise(rows):
        event = _payload(row)
        item = _item(event)
        if (
            row.fields.get("type"),
            event.get("type"),
            event.get("turn_id"),
            item.get("type"),
            item.get("phase"),
        ) != ("event_msg", "item_completed", anchor.turn_id, "AgentMessage", "final_answer"):
            continue
        item_id = item.get("id")
        if (
            match is not None
            or event.get("thread_id") != thread
            or type(event.get("completed_at_ms")) is not int
            or not isinstance(item_id, str)
            or not item_id.strip()
            or item_id == anchor.item_id
            or item
            != {
                "type": "AgentMessage",
                "id": item_id,
                "phase": "final_answer",
                "content": [{"type": "Text", "text": ""}],
            }
            or not _empty_final_mirror(mirror, item_id, anchor.turn_id)
        ):
            return None
        match = mirror.offset
    return match


@dataclass(slots=True)
class _Turn:
    submitted: Mapping[str, object]
    steered: tuple[Mapping[str, object], ...] = ()
    window_inputs: tuple[Mapping[str, object], ...] = ()
    admitted: int = 0
    started: bool = False
    input_seen: bool = False
    output: str | None = None
    seal: str | None = None
    unattributed_output: bool = False
    foreign_roots: dict[str, str] = field(default_factory=dict)
    successor_cut: str | None = None
    raw_calls: set[tuple[str, str]] = field(default_factory=set)
    raw_results: set[tuple[str, str]] = field(default_factory=set)
    empty_final_mirror: int | None = None


def _segment(
    rows: Sequence[RecordRow],
    anchor: CodexInputReceipt,
    submitted: Mapping[str, object],
    empty_mirror: int | None,
    *,
    allow_empty_completion: bool,
    steered: tuple[Mapping[str, object], ...],
) -> _Segment | Indeterminate:
    turn = _Turn(
        submitted,
        steered=steered,
        window_inputs=tuple(
            item
            for item in _window_inputs(rows, anchor.turn_id, submitted.get("client_id"))
            if item not in steered
        ),
        empty_final_mirror=empty_mirror,
    )
    for row in rows:
        if not _observe(turn, row, anchor):
            return Indeterminate("ambiguous")
    if not turn.seal or turn.admitted != len(steered):
        return Indeterminate("unsealed")
    if turn.raw_results - turn.raw_calls or (not turn.output and turn.unattributed_output):
        return Indeterminate("ambiguous")
    closed_empty = (
        empty_mirror is not None if allow_empty_completion else turn.successor_cut is not None
    )
    if not turn.output and not closed_empty:
        return Indeterminate("unsealed")
    return _Segment(turn.output, turn.successor_cut or turn.seal)


def _observe(turn: _Turn, row: RecordRow, anchor: CodexInputReceipt) -> bool:
    payload = _payload(row)
    kind = row.fields.get("type")
    if kind == "event_msg":
        native_turn = payload.get("turn_id")
        if native_turn == anchor.turn_id:
            return _turn_event(turn, row, payload, anchor)
        if isinstance(native_turn, str) and native_turn:
            return _foreign_event(turn, row, native_turn, anchor.turn_id)
    if turn.started and kind == "response_item":
        if row.offset == turn.empty_final_mirror:
            return turn.input_seen
        return _observe_response(turn, row, payload, anchor.turn_id)
    if not turn.started or turn.successor_cut is not None:
        return True
    return kind == "compacted" and _matches_compaction(payload, anchor.turn_id)


def _matches_compaction(payload: Mapping[str, object], turn_id: str) -> bool:
    # meiva:link docs/history/2026-12-14/codex-owner-turn-reconciliation.md
    history = payload.get("replacement_history")
    return (
        isinstance(payload.get("message"), str)
        and (history is None or is_object_list(history))
        and payload.get("turn_id", turn_id) == turn_id
        and payload.get("root_turn_id", turn_id) == turn_id
    )


def _foreign_event(turn: _Turn, row: RecordRow, native_turn: str, target: str) -> bool:
    event = _payload(row)
    if event.get("type") == "task_started":
        root = _foreign_root(turn, event, native_turn, target)
        if root is not None and native_turn not in turn.foreign_roots:
            turn.foreign_roots[native_turn] = root
            if turn.seal and root == native_turn and turn.successor_cut is None:
                turn.successor_cut = f"codex:{row.offset}"
            return True
        return not turn.started and event.get("root_turn_id") != target
    root = turn.foreign_roots.get(native_turn)
    if root is not None:
        return event.get("root_turn_id", root) == root
    return not turn.started and event.get("root_turn_id") != target


def _foreign_root(
    turn: _Turn, event: Mapping[str, object], native_turn: str, target: str
) -> str | None:
    if rollout_parent_start(event, native_turn):
        return native_turn
    source, root = event.get("turn_attribution"), event.get("root_turn_id")
    if not isinstance(root, str) or not is_object_dict(source):
        return None
    parent = source.get("parent_turn_id")
    if (
        isinstance(parent, str)
        and parent != native_turn
        and source.get("turn_id") == native_turn
        and source.get("root_turn_id") == root
        and (turn.foreign_roots.get(parent) == root or (turn.started and root == parent == target))
    ):
        return root
    return None


def _observe_response(
    turn: _Turn, row: RecordRow, payload: Mapping[str, object], native_turn: str
) -> bool:
    kind, role = payload.get("type"), payload.get("role")
    if kind == "message" and role == "developer":
        # Developer rows are model context the CLI or the host injected, never a submitted input
        # or a reply, so they neither prove nor break the input and completion match.
        return True
    context = _provider_context(payload, native_turn) if turn.successor_cut is None else None
    if context is not None:
        return context and not turn.input_seen
    if kind in (
        "function_call",
        "custom_tool_call",
        "function_call_output",
        "custom_tool_call_output",
    ):
        return _observe_raw_tool(turn, kind, payload)
    if turn.successor_cut is not None:
        return True
    if kind == "message" and role == "user":
        return _mirrors_input(turn, row, payload, native_turn)
    if kind == "agent_message" or (kind == "message" and role == "assistant"):
        turn.unattributed_output = True
        return True
    return False


def _mirrors_input(
    turn: _Turn, row: RecordRow, payload: Mapping[str, object], native_turn: str
) -> bool:
    entries = parse_rollout_line({**row.fields, "ordinal": row.offset}, record=MAIN_RECORD)
    if any(isinstance(entry, (Anomaly, Notice)) for entry in entries):
        return False
    return any(
        user_response_mirrors(payload, item, native_turn)
        for item in (turn.submitted, *turn.steered, *turn.window_inputs)
    )


def _provider_context(payload: Mapping[str, object], turn: str) -> bool | None:
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    if payload.get("type") != "message" or not is_object_dict(metadata):
        return None
    kinds = metadata.get("content_item_kinds")
    if not is_object_list(kinds) or not any(kind in _CONTEXT_KINDS for kind in kinds):
        return None
    if metadata.get("turn_id") != turn:
        return False
    role = payload.get("role")
    provenance = metadata.get("content_item_metadata")
    for shape in _CONTEXT_SHAPES:
        if kinds == list(shape):
            fields = [_CONTEXT_FIELDS[kind] for kind in shape]
            return all(expected == role for expected, _ in fields) and provenance == [
                witness for _, witness in fields
            ]
    return False


def _observe_raw_tool(turn: _Turn, kind: str, payload: Mapping[str, object]) -> bool:
    call_id = payload.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return False
    if kind.endswith("_output"):
        turn.raw_results.add((kind.removesuffix("_output"), call_id))
    else:
        turn.raw_calls.add((kind, call_id))
        if turn.successor_cut is None:
            turn.unattributed_output = True
    return True


def _turn_event(
    turn: _Turn, row: RecordRow, event: Mapping[str, object], anchor: CodexInputReceipt
) -> bool:
    kind = event.get("type")
    if kind == "task_started":
        if turn.started or not rollout_parent_start(event, anchor.turn_id):
            return False
        turn.started = True
        return True
    if not turn.started or event.get("root_turn_id", anchor.turn_id) != anchor.turn_id:
        return False
    if kind in ("task_complete", "turn_aborted"):
        return _seal_turn(turn, row, event)
    item = _item(event)
    if turn.seal and item.get("type") not in ("CommandExecution", "UserMessage"):
        return False
    return _turn_item(turn, row, item)


def _seal_turn(turn: _Turn, row: RecordRow, event: Mapping[str, object]) -> bool:
    if not turn.input_seen or turn.seal:
        return False
    summary = event.get("last_agent_message")
    if summary is not None and not isinstance(summary, str):
        return False
    if summary and summary.strip():
        turn.unattributed_output = True
    turn.seal = f"codex:{row.offset}"
    return True


def _window_inputs(
    rows: Sequence[RecordRow], turn_id: str, opening_key: object
) -> tuple[Mapping[str, object], ...]:
    if not isinstance(opening_key, str):
        return ()
    return tuple(
        item
        for row in rows
        if row.fields.get("type") == "event_msg"
        and (event := _payload(row)).get("type") == "item_completed"
        and event.get("turn_id") == turn_id
        and (item := _item(event))
        and _is_window_input(item, opening_key)
    )


def codex_record_input_keys(
    rows: Sequence[RecordRow], turn_id: str, opening_key: str, input_keys: tuple[str, ...]
) -> tuple[str, ...] | None:
    """Include MMH window notes in the provider's ordered steering receipts."""
    if input_keys and (input_keys[0] != opening_key or len(set(input_keys)) != len(input_keys)):
        return None
    windows = _window_inputs(rows, turn_id, opening_key)
    if not windows:
        return input_keys

    ordinary = input_keys[1:]
    notes = {key for item in windows if isinstance(key := item.get("client_id"), str)}
    offsets: dict[str, int] = {}
    for key in (*ordinary, *sorted(notes)):
        match = _input(rows, key)
        if match is None or match[0].turn_id != turn_id:
            return None
        offsets[key] = match[1].offset
    ordered = tuple(sorted(offsets, key=offsets.__getitem__))
    if tuple(key for key in ordered if key in ordinary) != ordinary:
        return None
    return (opening_key, *ordered)


def _is_window_input(item: Mapping[str, object], opening_key: str) -> bool:
    content = item.get("content")
    if item.get("type") != "UserMessage" or not is_object_list(content) or len(content) != 1:
        return False
    block = content[0]
    if not is_object_dict(block) or block.get("type") != "text":
        return False
    text = block.get("text")
    key = window_note_key(opening_key, text) if isinstance(text, str) else None
    return key is not None and item.get("client_id") == key


def _turn_item(turn: _Turn, row: RecordRow, item: Mapping[str, object]) -> bool:
    entries = parse_rollout_line({**row.fields, "ordinal": row.offset}, record=MAIN_RECORD)
    if any(isinstance(entry, Anomaly) for entry in entries):
        return False
    if item.get("type") == "UserMessage":
        if item == turn.submitted:
            turn.input_seen = True
            return True
        if not turn.input_seen or turn.seal:
            return False
        if item in turn.window_inputs:
            turn.output = None
            return True
        if item not in turn.steered:
            return False
        if turn.admitted == len(turn.steered) or item != turn.steered[turn.admitted]:
            return False
        turn.admitted += 1
        turn.output = None
        return True
    if key := output_key(entries):
        if not turn.input_seen:
            return False
        turn.output = turn.output or key
    return True
