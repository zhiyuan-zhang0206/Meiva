from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.output_evidence import (
    ClaudeTurnRecord,
    inspect_claude_append,
    read_claude_turn_record,
)
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session.evidence.model import (
    AbsentInSealedSegment,
    ConfirmedOutput,
    Indeterminate,
    InputAttempt,
    RecordBinding,
)

SESSION = "0190a000-0000-42e9-8c22-20126561f556"
WORKSPACE = Path("/work/subagents")
FIXTURE = Path(__file__).parent / "fixtures" / "subagents" / "main.jsonl"
INPUT_A = "0190a000-0000-4984-8d36-ba93f088e74a"
INPUT_B = "0190a000-0000-4e3f-8d6b-89f0757ebdfb"
ANSWER_A = "0190a000-0000-4168-8f0a-011516404bbd"
BUDGET = 1024 * 1024


def _attempt(key: str) -> InputAttempt:
    return InputAttempt(RecordBinding("binding-1", SESSION, 1), f"attempt-{key}", key)


def _rows(first: int, stop: int) -> list[bytes]:
    lines = FIXTURE.read_bytes().splitlines()[21:28]
    chosen = lines[first - 21 : stop - 21]
    return [
        line.replace(INPUT_A.encode(), key_uuid("A").encode()).replace(
            INPUT_B.encode(), key_uuid("B").encode()
        )
        for line in chosen
    ]


def _write(path: Path, rows: list[bytes]) -> None:
    _ = path.write_bytes(b"".join(row + b"\n" for row in rows))


def _record_path(root: Path) -> Path:
    path = project_record_path(root / "claude", WORKSPACE, SESSION)
    path.parent.mkdir(parents=True)
    return path


def _read(path: Path, key: str) -> ClaudeTurnRecord:
    return read_claude_turn_record(path.parents[2], WORKSPACE, _attempt(key), max_bytes=BUDGET)


def _row_at(path: Path, offset: int, end: int) -> dict[str, object]:
    return json.loads(path.read_bytes()[offset:end])


def test_one_read_names_the_input_and_output_rows(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    _write(path, _rows(21, 26))
    record = _read(path, "A")
    assert isinstance(record.reconciled.output, ConfirmedOutput)
    assert record.reconciled.output.output_key == f"claude:{ANSWER_A}"
    assert record.input_row is not None and record.output_row is not None
    assert _row_at(path, record.input_row.offset, record.input_row.end)["uuid"] == key_uuid("A")
    assert _row_at(path, record.output_row.offset, record.output_row.end)["uuid"] == ANSWER_A
    assert record.record_end == path.stat().st_size


def test_resume_keeps_the_earlier_turn_evidence_and_adds_the_successor(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    _write(path, _rows(21, 26))
    before = _read(path, "A")
    _write(path, _rows(21, 28))
    after = _read(path, "A")
    assert after.reconciled == before.reconciled
    assert (after.input_row, after.output_row) == (before.input_row, before.output_row)
    assert (
        after.record_end
        > before.record_end
        == path.stat().st_size - len(b"".join(_rows(26, 28))) - 2
    )
    successor = _read(path, "B")
    assert isinstance(successor.reconciled.output, ConfirmedOutput)
    assert successor.input_row is not None and successor.input_row.offset >= before.record_end


def test_a_late_row_of_the_first_turn_leaves_it_ambiguous(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    rows = _rows(21, 28)
    late = json.loads(rows[3])
    late["uuid"] = "late-block"
    late["parentUuid"] = ANSWER_A
    _write(path, [*rows, json.dumps(late).encode()])
    record = _read(path, "A")
    assert record.reconciled.output == Indeterminate("ambiguous")
    assert record.output_row is None and record.cut_row is None
    assert record.input_row is not None


@pytest.mark.parametrize("cut", [1, 40])
def test_a_half_row_after_a_crash_is_unsealed_not_absent(tmp_path: Path, cut: int) -> None:
    path = _record_path(tmp_path)
    rows = _rows(21, 28)
    _ = path.write_bytes(b"".join(row + b"\n" for row in rows[:5]) + rows[5][:cut])
    record = _read(path, "A")
    assert record.reconciled.output == Indeterminate("unsealed")
    assert record.reconciled.delivery == "unknown"
    assert (record.input_row, record.output_row, record.cut_row, record.record_end) == (
        None,
        None,
        None,
        0,
    )


def _row(kind: str, uuid: str, parent: str | None, **fields: object) -> dict[str, object]:
    return {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": SESSION,
        "timestamp": "2026-12-12T00:00:00.000Z",
        "isSidechain": False,
        **fields,
    }


def _write_dicts(path: Path, rows: list[dict[str, object]]) -> None:
    _write(path, [json.dumps(row).encode() for row in rows])


def _input_row(key: str, parent: str | None) -> dict[str, object]:
    return _row("user", key_uuid(key), parent, message={"role": "user", "content": key})


def test_proven_absence_names_the_closing_row(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    seal = _row(
        "assistant",
        "seal",
        key_uuid("A"),
        message={
            "role": "assistant",
            "id": "msg-1",
            "stop_reason": "end_turn",
            "content": [{"type": "thinking"}],
        },
    )
    _write_dicts(path, [_input_row("A", None), seal, _input_row("B", "seal")])
    record = _read(path, "A")
    assert isinstance(record.reconciled.output, AbsentInSealedSegment)
    assert record.cut_row is not None and record.output_row is None
    assert _row_at(path, record.cut_row.offset, record.cut_row.end)["uuid"] == "seal"


def test_multi_block_row_output_names_the_row(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    message = {
        "role": "assistant",
        "id": "msg-1",
        "stop_reason": "end_turn",
        "content": [{"type": "thinking"}, {"type": "text", "text": "answer"}],
    }
    _write_dicts(
        path, [_input_row("A", None), _row("assistant", "both", key_uuid("A"), message=message)]
    )
    record = _read(path, "A")
    assert isinstance(record.reconciled.output, ConfirmedOutput)
    assert record.reconciled.output.output_key == "claude:both:1"
    assert record.output_row is not None and record.cut_row is None
    assert _row_at(path, record.output_row.offset, record.output_row.end)["uuid"] == "both"


def _sealed_turn(answer: str = "answer") -> list[dict[str, object]]:
    message = {
        "role": "assistant",
        "id": "msg-1",
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": answer}],
    }
    return [_input_row("A", None), _row("assistant", "seal", key_uuid("A"), message=message)]


def _trailing_rows_the_cli_chains_after_the_final_row() -> list[dict[str, object]]:
    return [
        _row("attachment", "snapshot", "seal", attachment={"type": "prompt_snapshot"}),
        _row("system", "hooks", "snapshot", subtype="stop_hook_summary"),
    ]


def test_rows_the_cli_chains_after_the_final_row_do_not_unseal_the_turn(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    _write_dicts(path, [*_sealed_turn(), *_trailing_rows_the_cli_chains_after_the_final_row()])
    sealed = _read(path, "A")
    assert isinstance(sealed.reconciled.output, ConfirmedOutput)
    assert sealed.output_row is not None and sealed.output_row.uuid == "seal"


def _isolation_latch(side: str, kind: str = "isolation-latch") -> dict[str, object]:
    return {"type": kind, "sessionId": SESSION, "side": side}


@pytest.mark.parametrize("kind", ["isolation-latch", "isolation_latch"])
@pytest.mark.parametrize("side", ["connectors", "web", "mcp", "ide"])
@pytest.mark.parametrize("positions", [(0,), (1,), (2,), (3,), (0, 1, 2, 3)])
def test_bound_isolation_latch_is_transparent_at_every_turn_position(
    tmp_path: Path, positions: tuple[int, ...], side: str, kind: str
) -> None:
    path = _record_path(tmp_path)
    message = {"role": "assistant", "id": "multi-block"}
    rows = [
        _input_row("A", None),
        _row(
            "assistant",
            "text",
            key_uuid("A"),
            apiBlockIndex=0,
            message={
                **message,
                "content": [{"type": "text", "text": "answer"}],
            },
        ),
        _row(
            "assistant",
            "seal",
            "text",
            apiBlockIndex=1,
            message={
                **message,
                "stop_reason": "end_turn",
                "content": [{"type": "thinking"}],
            },
        ),
    ]
    _write_dicts(path, rows)
    before = _read(path, "A")
    for position in reversed(positions):
        rows.insert(position, _isolation_latch(side, kind))
    _write_dicts(path, [*rows, {"type": "file-history-delta"}])
    after = _read(path, "A")
    assert isinstance(after.reconciled.output, ConfirmedOutput)
    assert after.reconciled == before.reconciled
    assert after.output_row is not None and after.output_row.uuid == "text"
    assert after.seal_row is not None and after.seal_row.uuid == "seal"
    assert after.record_end > before.record_end


@pytest.mark.parametrize("kind", ["isolation-latch", "isolation_latch"])
@pytest.mark.parametrize("side", ["web", "mcp"])
@pytest.mark.parametrize("position", [1, 2], ids=["before-seal", "after-seal"])
@pytest.mark.parametrize(
    "variant",
    [
        {"sessionId": "0190a000-0000-4fcc-8e69-c203f72bebd3"},
        {"sessionId": SESSION.upper()},
        {"side": ""},
        {"side": None},
        {"side": ["web"]},
        {"message": {}},
        {"parentUuid": "seal"},
        {"uuid": None},
        {"isSidechain": True},
        {"type": "unknown_latch"},
    ],
)
def test_unproven_isolation_latch_shapes_still_prevent_sealing(
    tmp_path: Path, variant: dict[str, object], position: int, side: str, kind: str
) -> None:
    path = _record_path(tmp_path)
    rows = _sealed_turn()
    rows.insert(position, {**_isolation_latch(side, kind), **variant})
    _write_dicts(path, rows)
    assert _read(path, "A").reconciled.output == Indeterminate("ambiguous")


@pytest.mark.parametrize("side", ["connectors", "web"])
@pytest.mark.parametrize("session", ["not-a-uuid", SESSION.upper()])
def test_isolation_latch_requires_canonical_uuid_even_when_it_matches_binding(
    session: str, side: str
) -> None:
    attempt = InputAttempt(RecordBinding("binding-1", session, 1), "attempt-A", "A")
    rows = [*_sealed_turn(), _isolation_latch(side)]
    data = b"".join(json.dumps({**row, "sessionId": session}).encode() + b"\n" for row in rows)
    assert inspect_claude_append(data, attempt).reconciled.output == Indeterminate("ambiguous")


@pytest.mark.parametrize("side", ["connectors", "web"])
@pytest.mark.parametrize("missing", ["end", "output"])
def test_isolation_latch_cannot_supply_missing_turn_evidence(
    tmp_path: Path, missing: str, side: str
) -> None:
    path = _record_path(tmp_path)
    message: dict[str, object] = {"role": "assistant", "id": "msg-fixture"}
    if missing == "end":
        message["content"] = [{"type": "text", "text": "answer"}]
    else:
        message.update(stop_reason="end_turn", content=[{"type": "thinking"}])
    assistant = _row("assistant", "final", key_uuid("A"), message=message)
    latch = _isolation_latch(side)
    _write_dicts(path, [_input_row("A", None), latch, assistant, latch])
    assert _read(path, "A").reconciled.output == Indeterminate("unsealed")


@pytest.mark.parametrize("side", ["connectors", "web"])
def test_isolation_latch_preserves_the_parent_check(tmp_path: Path, side: str) -> None:
    path = _record_path(tmp_path)
    opening, seal = _sealed_turn()
    _write_dicts(
        path, [opening, _isolation_latch(side), {**seal, "parentUuid": "unrelated-parent"}]
    )
    assert _read(path, "A").reconciled.output == Indeterminate("ambiguous")


def test_a_successor_after_the_trailing_rows_closes_the_turn(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    _write_dicts(
        path,
        [
            *_sealed_turn(),
            *_trailing_rows_the_cli_chains_after_the_final_row(),
            _input_row("B", "hooks"),
        ],
    )
    assert isinstance(_read(path, "A").reconciled.output, ConfirmedOutput)
    assert isinstance(_read(path, "B").reconciled.output, Indeterminate)


def test_a_successor_forked_from_the_seal_past_the_trailing_rows_is_ambiguous(
    tmp_path: Path,
) -> None:
    path = _record_path(tmp_path)
    _write_dicts(
        path,
        [
            *_sealed_turn(),
            *_trailing_rows_the_cli_chains_after_the_final_row(),
            _input_row("B", "seal"),
        ],
    )
    assert _read(path, "A").reconciled.output == Indeterminate("ambiguous")


def test_a_conversation_row_after_the_seal_is_ambiguous(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    result = _row(
        "user",
        "late-result",
        "hooks",
        message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t"}]},
    )
    _write_dicts(
        path, [*_sealed_turn(), *_trailing_rows_the_cli_chains_after_the_final_row(), result]
    )
    assert _read(path, "A").reconciled.output == Indeterminate("ambiguous")


@pytest.mark.parametrize("trailing_kind", ["unknown-type-row", "attachment"])
def test_an_unknown_or_unchained_row_after_the_seal_is_still_refused(
    tmp_path: Path, trailing_kind: str
) -> None:
    path = _record_path(tmp_path)
    if trailing_kind == "unknown-type-row":
        stray = _row("mystery-row", "stray", "seal")
    else:
        stray = _row("attachment", "stray", "not-in-the-chain", attachment={"type": "date"})
    _write_dicts(path, [*_sealed_turn(), stray])
    assert _read(path, "A").reconciled.output == Indeterminate("ambiguous")


def test_an_unsealed_continuation_of_the_final_message_after_trailing_rows_is_not_sealed(
    tmp_path: Path,
) -> None:
    path = _record_path(tmp_path)
    first = _sealed_turn()
    continuation = _row(
        "assistant",
        "more",
        "hooks",
        message={
            "role": "assistant",
            "id": "msg-1",
            "content": [{"type": "thinking", "thinking": ""}],
        },
    )
    _write_dicts(path, [*first, *_trailing_rows_the_cli_chains_after_the_final_row(), continuation])
    assert _read(path, "A").reconciled.output == Indeterminate("ambiguous")


@pytest.mark.parametrize("aborted", [False, True])
def test_a_continuation_with_a_stop_reason_seals_only_when_it_was_not_aborted(
    tmp_path: Path, aborted: bool
) -> None:
    path = _record_path(tmp_path)
    ending = _row(
        "assistant",
        "more",
        "hooks",
        message={
            "role": "assistant",
            "id": "msg-1",
            "stop_reason": "end_turn",
            "content": [{"type": "thinking", "thinking": ""}],
        },
        isAbortedMidStream=aborted,
    )
    _write_dicts(
        path, [*_sealed_turn(), *_trailing_rows_the_cli_chains_after_the_final_row(), ending]
    )
    output = _read(path, "A").reconciled.output
    assert isinstance(output, Indeterminate) is aborted


def _automatic_compaction() -> list[dict[str, object]]:
    return [
        _input_row("A", None),
        _row(
            "assistant",
            "before",
            key_uuid("A"),
            message={
                "role": "assistant",
                "id": "before-compaction",
                "content": [{"type": "text", "text": "Working on it."}],
            },
        ),
        _row(
            "system",
            "boundary",
            None,
            subtype="compact_boundary",
            logicalParentUuid="before",
            compactMetadata={"trigger": "auto"},
        ),
        _row("attachment", "context", "boundary", attachment={"type": "session_context"}),
        _row(
            "user",
            "summary",
            "context",
            isCompactSummary=True,
            isVisibleInTranscriptOnly=True,
            message={"role": "user", "content": "Summary of earlier context"},
        ),
        _row(
            "assistant",
            "thinking",
            "summary",
            apiBlockIndex=0,
            message={
                "role": "assistant",
                "id": "after-compaction",
                "stop_reason": "end_turn",
                "content": [{"type": "thinking", "thinking": ""}],
            },
        ),
        _row(
            "assistant",
            "answer",
            "thinking",
            apiBlockIndex=1,
            message={
                "role": "assistant",
                "id": "after-compaction",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Finished."}],
            },
        ),
    ]


def test_automatic_compaction_follows_the_logical_parent_and_the_final_message_blocks(
    tmp_path: Path,
) -> None:
    path = _record_path(tmp_path)
    _write_dicts(path, [*_automatic_compaction(), _input_row("B", "answer")])
    record = _read(path, "A")
    assert isinstance(record.reconciled.output, ConfirmedOutput)
    assert record.reconciled.output.output_key == "claude:before"
    assert record.input_row is not None and record.input_row.uuid == key_uuid("A")
    assert record.output_row is not None and record.output_row.uuid == "before"
    assert record.seal_row is not None and record.seal_row.uuid == "answer"


@pytest.mark.parametrize(
    ("position", "changed"),
    [
        (2, {"logicalParentUuid": key_uuid("A")}),
        (2, {"logicalParentUuid": "some-other-branch"}),
        (2, {"parentUuid": "before"}),
        (2, {"compactMetadata": {"trigger": "manual"}}),
        (2, {"sessionId": "other-session"}),
        (2, {"isSidechain": True}),
        (3, {"sessionId": "other-session"}),
        (4, {"isCompactSummary": False}),
        (4, {"isVisibleInTranscriptOnly": False}),
        (4, {"message": {"role": "user", "content": ""}}),
        (4, {"parentUuid": "boundary"}),
        (5, {"apiBlockIndex": 1}),
        (6, {"isAbortedMidStream": True}),
    ],
)
def test_automatic_compaction_requires_the_exact_main_chain(
    tmp_path: Path, position: int, changed: dict[str, object]
) -> None:
    path = _record_path(tmp_path)
    rows = _automatic_compaction()
    rows[position].update(changed)
    _write_dicts(path, rows)
    record = _read(path, "A")
    assert isinstance(record.reconciled.output, Indeterminate)
    assert record.seal_row is None


def test_automatic_compaction_requires_a_summary_before_output(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    rows = _automatic_compaction()
    _ = rows.pop(4)
    rows[4]["parentUuid"] = "context"
    _write_dicts(path, rows)
    assert isinstance(_read(path, "A").reconciled.output, Indeterminate)


def test_a_compaction_summary_outside_its_bridge_does_not_close_the_turn(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    rows = _automatic_compaction()
    rows.insert(5, dict(rows[4], uuid="second-summary", parentUuid="summary"))
    rows[6]["parentUuid"] = "second-summary"
    _write_dicts(path, rows)
    assert isinstance(_read(path, "A").reconciled.output, Indeterminate)


def test_automatic_compaction_requires_a_normal_stop(tmp_path: Path) -> None:
    path = _record_path(tmp_path)
    rows = _automatic_compaction()
    for row in rows[-2:]:
        message = row["message"]
        assert isinstance(message, dict)
        message["stop_reason"] = "max_tokens"
    _write_dicts(path, rows)
    record = _read(path, "A")
    assert isinstance(record.reconciled.output, Indeterminate)
    assert record.seal_row is None


def test_an_automatic_compaction_on_an_old_branch_after_a_successor_is_ambiguous(
    tmp_path: Path,
) -> None:
    path = _record_path(tmp_path)
    late_boundary = dict(_automatic_compaction()[2], logicalParentUuid="seal")
    _write_dicts(path, [*_sealed_turn(), _input_row("B", "seal"), late_boundary])
    assert _read(path, "A").reconciled.output == Indeterminate("ambiguous")
