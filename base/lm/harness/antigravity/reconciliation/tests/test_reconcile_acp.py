from __future__ import annotations

import json
from pathlib import Path

from base.lm.harness.antigravity.reconciliation.queue_files import reconcile_acp_inputs
from base.lm.harness.antigravity.reconciliation.tests.test_reconcile import home_with_queue
from base.lm.harness.antigravity.transcript.input_store import (
    ROW_KEY,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.delivery import Reconciliation
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES

SESSION = "conversation-1"


def record_of(home: Path) -> Path:
    path = home / ".gemini/antigravity-cli/brain" / SESSION / ".system_generated/logs"
    path.mkdir(parents=True)
    return path / "transcript_full.jsonl"


def write(path: Path, *texts: str) -> None:
    rows = [
        {"type": "USER_INPUT", "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"}
        for text in texts
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def sent(path: Path, key: str, text: str, floor: int = 0) -> None:
    record_sent_input(
        inputs_path(path), key=key, min_offset=floor, text_sha256=text_sha256(text), image_count=0
    )


def test_an_equal_record_after_two_sends_does_not_confirm_either_attempt(
    tmp_path: Path,
) -> None:
    path = record_of(tmp_path)
    sent(path, "unwritten-before-crash", "continue")
    sent(path, "written-after-crash", "continue")
    write(path, "continue")

    answers = reconcile_acp_inputs(
        tmp_path, SESSION, ["unwritten-before-crash", "written-after-crash"]
    )

    assert answers == {
        "unwritten-before-crash": Reconciliation.UNKNOWN,
        "written-after-crash": Reconciliation.UNKNOWN,
    }


def test_same_text_without_ledger_or_marker_does_not_confirm_delivery(tmp_path: Path) -> None:
    path = record_of(tmp_path)
    rows = [
        {"type": "USER_INPUT", "content": "<USER_REQUEST>\nB\n</USER_REQUEST>", ROW_KEY: "k1"},
    ]
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    answers = reconcile_acp_inputs(tmp_path, SESSION, ["k1"])
    assert answers == {"k1": Reconciliation.UNKNOWN}


def test_an_input_sent_but_not_recorded_is_not_confirmed_by_an_equal_earlier_row(
    tmp_path: Path,
) -> None:
    path = record_of(tmp_path)
    write(path, "B")
    sent(path, "k1", "B", floor=path.stat().st_size)
    answers = reconcile_acp_inputs(tmp_path, SESSION, ["k1", "k2"])
    assert answers == {"k1": Reconciliation.UNKNOWN, "k2": Reconciliation.UNKNOWN}


def test_a_row_with_a_legacy_marker_confirms_the_key_it_names(tmp_path: Path) -> None:
    path = record_of(tmp_path)
    write(path, f"<!-- meiva-input:{text_sha256('k1')} -->\nold")
    answers = reconcile_acp_inputs(tmp_path, SESSION, ["k1", "k2"])
    assert answers == {"k1": Reconciliation.IN_CONTEXT, "k2": Reconciliation.UNKNOWN}


def test_bound_input_in_oversized_transcript_only_retains_a_display_association(
    tmp_path: Path,
) -> None:
    path = record_of(tmp_path)
    pad = b'{"type":"PLANNER_RESPONSE","content":"' + b"x" * (MAX_BLOCK_BYTES + 1024) + b'"}\n'
    row = (
        json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}) + "\n"
    ).encode()
    _ = path.write_bytes(pad + row)
    offset = len(pad)
    sent(path, "k-bound", "hi", floor=offset)
    record_bound_inputs(inputs_path(path), {offset: "k-bound"})

    answers = reconcile_acp_inputs(tmp_path, SESSION, ["k-bound", "k-missing"])
    assert answers == {
        "k-bound": Reconciliation.UNKNOWN,
        "k-missing": Reconciliation.UNKNOWN,
    }


def test_unbound_sent_input_in_oversized_transcript_tail_is_unknown(
    tmp_path: Path,
) -> None:
    path = record_of(tmp_path)
    pad = b'{"type":"PLANNER_RESPONSE","content":"' + b"x" * (MAX_BLOCK_BYTES + 1024) + b'"}\n'
    row = (
        json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\ntail steer\n</USER_REQUEST>"})
        + "\n"
    ).encode()
    _ = path.write_bytes(pad + row)
    sent(path, "k-tail", "tail steer", floor=len(pad))

    answers = reconcile_acp_inputs(tmp_path, SESSION, ["k-tail", "k-other"])
    assert answers == {
        "k-tail": Reconciliation.UNKNOWN,
        "k-other": Reconciliation.UNKNOWN,
    }


def test_native_queue_evidence_controls_recovery_when_a_heuristic_binding_exists(
    tmp_path: Path,
) -> None:
    home = home_with_queue(tmp_path)
    path = record_of(home)
    write(path, "continue")
    sent(path, "k-waiting", "continue")
    record_bound_inputs(inputs_path(path), {0: "k-waiting"})

    assert reconcile_acp_inputs(home, SESSION, ["k-waiting", "k-delivered", "k-missing"]) == {
        "k-waiting": Reconciliation.PERSISTED_UNDELIVERED,
        "k-delivered": Reconciliation.IN_CONTEXT,
        "k-missing": Reconciliation.UNKNOWN,
    }
