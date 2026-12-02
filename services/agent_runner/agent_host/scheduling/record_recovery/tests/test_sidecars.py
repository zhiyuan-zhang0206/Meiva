from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.antigravity.timing_store import store_timings, timing_path
from base.lm.harness.antigravity.trajectory import Trajectory, parse_trajectory
from base.lm.harness.antigravity.transcript.input_store import (
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.session.transcript.record_file import RecordReadBudgetError
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceUnprovenError,
    pin_cut,
    probe,
)
from services.agent_runner.agent_host.scheduling.record_recovery.import_proof import (
    registry_cuts_match,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    TIMING,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.sidecars import (
    pin_timing_cut,
    read_input_ledger,
    read_timings,
)

_BUDGET = ReadBudget(max_bytes=4096, max_rows=16, max_prefix_bytes=4096)
_STAMP = "2026-11-29T00:22:00Z"


def _trajectory(duration: str) -> Trajectory:
    return parse_trajectory(
        {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "numTotalSteps": 1,
            "trajectory": {
                "steps": [
                    {
                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "metadata": {"createdAt": _STAMP},
                        "plannerResponse": {
                            "thinking": "check source",
                            "thinkingDuration": duration,
                        },
                    }
                ]
            },
        }
    )


def test_timing_only_changes_keep_the_original_planner_identity(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    prior = b'{"type":"USER_INPUT","content":"wait for callback"}\n'
    planner = json.dumps(
        {
            "type": "PLANNER_RESPONSE",
            "step_index": 0,
            "created_at": _STAMP,
            "thinking": "check source",
            "content": "callback",
        }
    )
    _ = record.write_bytes(prior + planner.encode() + b"\n")
    record_stamp = probe(record)
    assert read_timings(record, budget=_BUDGET).stamp is None

    store_timings(record, _trajectory("1s"))
    first = read_timings(record, budget=_BUDGET)
    main_end = pin_cut(record, record.stat().st_size, _BUDGET)
    main = SourceRegistration(RECORD, "main", record, "physical", ZERO_CUT, ZERO_CUT, main_end)
    timing = SourceRegistration(
        TIMING, "timing", timing_path(record), "first", ZERO_CUT, ZERO_CUT, first.cut
    )
    assert registry_cuts_match((main, timing), _BUDGET)

    store_timings(record, _trajectory("2s"))
    assert not registry_cuts_match((main, timing), _BUDGET)
    revised = read_timings(record, budget=_BUDGET)
    assert probe(record) == record_stamp
    assert revised.stamp != first.stamp
    assert revised.cut.anchor_digest != first.cut.anchor_digest
    (original,), (later,) = first.candidates, revised.candidates
    assert original.main_offset == later.main_offset == len(prior)
    assert original.key == later.key
    assert original.data["ms"] == 1000
    assert later.data["ms"] is None


def test_input_ledger_duplicates_and_late_binding_keep_native_input_identity(
    tmp_path: Path,
) -> None:
    ledger = inputs_path(tmp_path / "transcript_full.jsonl")
    for _ in range(2):
        record_sent_input(
            ledger, key="input-1", min_offset=100, text_sha256=text_sha256("input"), image_count=0
        )
    first = read_input_ledger(ledger, ZERO_CUT, end=None, budget=_BUDGET)
    sent, duplicate = first.candidates
    assert duplicate.key == sent.key
    assert duplicate.content_digest == sent.content_digest
    assert duplicate.source_offset != sent.source_offset
    assert sent.key == "sent:input-1"
    assert sent.main_offset is None

    record_bound_inputs(ledger, {134: "input-1"})
    later = read_input_ledger(ledger, first.cut, end=None, budget=_BUDGET)
    (bound,) = later.candidates
    assert bound.key == "bound:input-1"
    assert bound.main_offset == 134
    assert later.cut.ordinal == first.cut.ordinal + 1


def test_ledger_row_is_incomplete_until_its_newline_even_when_json_is_valid(tmp_path: Path) -> None:
    ledger = tmp_path / "meiva-inputs.jsonl"
    _ = ledger.write_bytes(b'{"kind":"bound","offset":23,"key":"k"}')
    first = read_input_ledger(ledger, ZERO_CUT, end=None, budget=_BUDGET)
    assert first.cut == ZERO_CUT and not first.candidates
    with ledger.open("ab") as append:
        _ = append.write(b'\n{"kind":"invented","key":"k"}\n')
    with pytest.raises(SourceUnprovenError, match="unknown complete input ledger entry"):
        _ = read_input_ledger(ledger, first.cut, end=None, budget=_BUDGET)


def test_large_timing_snapshot_and_oversized_planner_row_drain_in_chunks(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    steps: list[dict[str, object]] = []
    lines: list[bytes] = []
    for idx in range(7):
        thinking = ("big-" + "a" * 900) if idx == 3 else f"thought-{idx}-" + ("b" * 120)
        stamp = f"2026-11-29T00:22:{idx:02d}Z"
        lines.append(
            (
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": idx,
                        "created_at": stamp,
                        "thinking": thinking,
                        "content": f"reply-{idx}",
                    }
                )
                + "\n"
            ).encode()
        )
        steps.append(
            {
                "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                "status": "CORTEX_STEP_STATUS_DONE",
                "metadata": {"createdAt": stamp},
                "plannerResponse": {"thinking": thinking, "thinkingDuration": f"{idx + 1}s"},
            }
        )
    _ = record.write_bytes(b"".join(lines))
    store_timings(
        record,
        parse_trajectory(
            {
                "status": "CASCADE_RUN_STATUS_IDLE",
                "numTotalSteps": len(steps),
                "trajectory": {"steps": steps},
            }
        ),
    )

    budget = ReadBudget(
        max_bytes=512,
        max_rows=2,
        max_prefix_bytes=512,
        max_row_bytes=4096,
        max_sidecar_bytes=65536,
    )
    assert timing_path(record).stat().st_size > budget.max_bytes

    checkpoint = None
    cut = ZERO_CUT
    chunks = 0
    seen_offsets: list[int | None] = []
    while True:
        batch = read_timings(record, budget=budget, cut=cut, checkpoint=checkpoint)
        chunks += 1
        seen_offsets.extend(item.main_offset for item in batch.candidates)
        cut = batch.cut
        checkpoint = batch.timing_check
        if not batch.more:
            break

    assert chunks >= 4
    assert len(seen_offsets) == 7
    assert cut.ordinal == 7
    assert cut == pin_timing_cut(record, budget=budget)

    tight = ReadBudget(
        max_bytes=256,
        max_rows=2,
        max_prefix_bytes=256,
        max_row_bytes=512,
        max_sidecar_bytes=65536,
    )
    with pytest.raises(RecordReadBudgetError, match="timing planner row exceeds the read budget"):
        _ = pin_timing_cut(record, budget=tight)

    tiny_sidecar = ReadBudget(
        max_bytes=256,
        max_rows=2,
        max_prefix_bytes=256,
        max_row_bytes=4096,
        max_sidecar_bytes=128,
    )
    with pytest.raises(RecordReadBudgetError, match="timing snapshot exceeds the read budget"):
        _ = read_timings(record, budget=tiny_sidecar)
