"""A Codex turn whose record holds developer context messages inside the turn.

Agents 9695 and 9711 (2026-12-18) had `task_complete` and a final answer in such a record, but the
reconciler answered "ambiguous" because one developer row carried a context shape it did not list:
our own parser blocked the agent. Developer rows are model context the CLI or the host injected,
never a submitted input or a reply, so the input and completion proof ignores them (decision
2026-12-18, rule 4). The record projection reads the same turn as completed.
"""

from __future__ import annotations

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.codex.transcript.output_evidence import inspect_codex_rows
from base.lm.harness.codex.transcript.parse import parse_rollout
from base.lm.harness.codex.transcript.tests.support import Obj, load_lines, project, sent
from base.lm.harness.session.evidence.model import (
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    ReconciledInput,
    RecordBinding,
)
from base.lm.harness.session.evidence.record import RecordRow
from base.lm.harness.session.transcript.entries import MAIN_RECORD
from base.lm.system_note import context_window_key, context_window_note

_THREAD = "01a1cef8-fc70-77a0-a68c-ed481c6ed343"
_TURN = "01a1cef8-fcef-7122-823f-3ed2bdf1ba67"
_KEY = "cid-s1-a"
_SCENARIO = "unlisted_developer_context/rollout.jsonl"

_STEER_THREAD = "01a1cef9-b235-7ac0-88c7-b67ca3f7641a"
_STEER_TURN = "01a1cef9-b24f-7d73-961b-a77a83fbadc5"
_STEER_KEYS = ("cid-s2-a", "cid-s2-steer")
_HARNESS = {"provenance": {"type": "harness", "hook": False}}
_DEVELOPER_CONTEXT: tuple[tuple[list[str], list[object]], ...] = (
    (
        [
            "generic.developer_instructions",
            "memories.instructions",
            "host_skills.instructions",
            "permissions.instructions",
            "collaboration_mode.instructions",
        ],
        [
            {
                "provenance": {
                    "type": "developer_instructions",
                    "from_additional_requirements": False,
                }
            },
            {"provenance": {"type": "memories"}},
            {"provenance": {"type": "skills"}},
            _HARNESS,
            _HARNESS,
        ],
    ),
    (["memories.instructions"], [{"provenance": {"type": "memories"}}]),
    (["model.base_instructions"], [_HARNESS]),
    (["tools.incremental_update"], [_HARNESS]),
    (["future.unlisted_context"], [{"provenance": {"type": "future"}}]),
)


def _rows(lines: list[Obj]) -> list[RecordRow]:
    return [RecordRow(index, index + 1, line) for index, line in enumerate(lines)]


def _developer_row(kinds: list[str], provenance: list[object], index: int) -> Obj:
    text = (
        "<meiva_handoff>When a reply is meant for the user, put MEIVA_DISPLAY_TO_USER alone on"
        " its first line.</meiva_handoff>"
        if index == 0
        else f"developer context {index}"
    )
    return {
        "timestamp": "2026-11-12T08:57:13.043Z",
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": text}],
            "internal_chat_message_metadata_passthrough": {
                "turn_id": _STEER_TURN,
                "create_time": 1794473833.0,
                "content_item_kinds": kinds,
                "content_item_metadata": provenance,
            },
        },
    }


def _steered_turn_with_developer_context() -> list[Obj]:
    """The 9695 shape: five developer rows, two inputs steered into one turn, one normal stop."""
    lines = load_lines("steer/rollout.jsonl")
    developer = [
        _developer_row(kinds, provenance, index)
        for index, (kinds, provenance) in enumerate(_DEVELOPER_CONTEXT)
    ]
    return [*lines[:2], *developer, *lines[2:]]


def _prove(lines: list[Obj], thread: str, keys: tuple[str, ...]) -> ReconciledInput:
    attempt = InputAttempt(RecordBinding(thread, thread, 1), keys[0], keys[0])
    # The arguments the host's completion proof and `meiva agents reconcile` both pass.
    return inspect_codex_rows(_rows(lines), attempt, allow_empty_completion=True, steered=keys[1:])


def test_the_reconciler_proves_the_turn_despite_an_unlisted_developer_shape() -> None:
    lines = load_lines(_SCENARIO)
    attempt = InputAttempt(RecordBinding(_THREAD, _THREAD, 1), _KEY, _KEY)
    output = inspect_codex_rows(_rows(lines), attempt).output
    assert isinstance(output, ConfirmedOutput)
    assert output.segment.segment_id == _TURN
    assert isinstance(_prove(lines, _THREAD, (_KEY,)).output, ConfirmedOutput)


def test_the_completion_proof_adopts_a_steered_turn_after_developer_context() -> None:
    output = _prove(_steered_turn_with_developer_context(), _STEER_THREAD, _STEER_KEYS).output
    assert isinstance(output, ConfirmedOutput)
    assert output.segment.segment_id == _STEER_TURN


def test_developer_context_does_not_stand_in_for_a_missing_steered_input() -> None:
    lines = _steered_turn_with_developer_context()
    output = _prove(lines, _STEER_THREAD, (*_STEER_KEYS, "cid-never-sent")).output
    assert output == Indeterminate("ambiguous")


def test_developer_context_does_not_stand_in_for_a_missing_task_complete() -> None:
    lines = [
        line
        for line in _steered_turn_with_developer_context()
        if not (line.get("type") == "event_msg" and _payload_type(line) == "task_complete")
    ]
    assert _prove(lines, _STEER_THREAD, _STEER_KEYS).output == Indeterminate("unsealed")


def _payload_type(line: Obj) -> object:
    payload = line.get("payload")
    return payload.get("type") if is_object_dict(payload) else None


def test_the_record_projection_reads_the_turn_as_completed_with_its_answer() -> None:
    rollout = parse_rollout(load_lines(_SCENARIO), record=MAIN_RECORD)
    _, projection = project(rollout, sent(_KEY, "", key="k1"))
    assert [(item.input_key, item.turn) for item in projection.deliveries] == [("k1", _TURN)]
    assert [(item.turn, item.reason) for item in projection.turns_closed] == [(_TURN, "completed")]
    replies = [draft for draft in projection.drafts if draft.kind.value == "agent_chat"]
    assert replies, "the final answer is on the timeline"


def test_window_note_is_context_evidence_without_an_inbox_receipt() -> None:
    initial, steer = _STEER_KEYS
    text = context_window_note(1, "Standing guidance.")
    key = context_window_key(initial, 1)
    lines = load_lines("steer/rollout.jsonl")
    for line in lines:
        payload = line.get("payload")
        if not is_object_dict(payload):
            continue
        item = payload.get("item")
        if is_object_dict(item) and item.get("client_id") == steer:
            item["client_id"] = key
            item["content"] = [{"type": "text", "text": text}]
        if line.get("ordinal") == 17:
            payload["content"] = [{"type": "input_text", "text": text}]

    result = _prove(lines, _STEER_THREAD, (initial,))
    assert isinstance(result.output, ConfirmedOutput)
    assert _prove(lines, _STEER_THREAD, _STEER_KEYS).output == Indeterminate("ambiguous")
