from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path

import pytest

from base.lm.harness.session.transcript.record_file import (
    RecordReadBudgetError,
    extend_jsonl_anchor,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    PrefixCheck,
    ReadBudget,
    RowWitness,
    SourceCandidate,
    SourceCut,
    SourceUnprovenError,
    pin_cut,
    prefix_checkpoint,
    prefix_observation,
    probe,
    read_jsonl,
    record_identity,
)
from services.agent_runner.agent_host.scheduling.record_recovery.import_proof import (
    ReanchorRequest,
    reanchor_record,
)

_BUDGET = ReadBudget(max_bytes=128, max_rows=4, max_prefix_bytes=512)
_REPLY = b'{"type":"agent_message","message":"deferred reply"}'
_START = b'{"type":"start"}\n'


def test_partial_line_stays_behind_the_saved_cursor(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    _ = record.write_bytes(_START + _REPLY)
    first = read_jsonl(record, ZERO_CUT, end=None, budget=_BUDGET)
    ordered = sha256(bytes.fromhex(ZERO_CUT.anchor_digest) + sha256(_START).digest())
    assert first.cut == SourceCut(len(_START), 1, ordered.hexdigest())
    assert len(first.candidates) == 1
    assert not first.more

    with record.open("ab") as append:
        _ = append.write(b"\n")
    second = read_jsonl(record, first.cut, end=None, budget=_BUDGET)
    assert second.stamp != first.stamp
    assert [entry.data["type"] for entry in second.candidates] == ["agent_message"]
    assert [entry.main_offset for entry in second.candidates] == [len(_START)]
    assert second.cut.ordinal == 2


def test_same_bytes_can_prove_a_replaced_file_and_a_mutated_prefix_cannot(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    _ = record.write_bytes(_START)
    cut = pin_cut(record, len(_START), _BUDGET)
    replacement = tmp_path / "other"
    _ = replacement.write_bytes(_START + b"{}\n")
    _ = replacement.replace(record)
    result = read_jsonl(record, cut, end=None, budget=_BUDGET)
    assert [entry.main_offset for entry in result.candidates] == [len(_START)]

    _ = record.write_bytes(_START.replace(b"start", b"other") + b"{}\n")
    with pytest.raises(SourceUnprovenError, match="ordered source prefix"):
        _ = read_jsonl(record, cut, end=None, budget=_BUDGET)


def test_sealed_range_excludes_later_rows_and_refuses_a_partial_cut(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    _ = record.write_bytes(_START + _REPLY + b"\n")
    end = len(_START)
    cut = pin_cut(record, end, _BUDGET)
    first = read_jsonl(record, ZERO_CUT, end=end, budget=_BUDGET)
    second = read_jsonl(record, cut, end=None, budget=_BUDGET)
    assert first.cut == cut
    assert [entry.main_offset for entry in first.candidates] == [0]
    assert [entry.main_offset for entry in second.candidates] == [end]

    with pytest.raises(SourceUnprovenError, match="complete line boundary"):
        _ = pin_cut(record, end - 1, _BUDGET)
    with pytest.raises(SourceUnprovenError, match="ends inside"):
        _ = read_jsonl(record, ZERO_CUT, end=end - 1, budget=_BUDGET)


def test_row_budget_offers_continuation_and_oversized_lines_fail_closed(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    _ = record.write_bytes(_START + _REPLY + b"\n")
    first = read_jsonl(record, ZERO_CUT, end=None, budget=ReadBudget(128, 1, 512))
    assert first.more
    assert first.cut.position == len(_START)
    with pytest.raises(RecordReadBudgetError, match="single complete source row"):
        _ = read_jsonl(record, first.cut, end=None, budget=ReadBudget(4, 1, 512))
    second = read_jsonl(record, first.cut, end=None, budget=ReadBudget(128, 1, 4))
    assert second.cut.ordinal == 2


def test_completed_corrupt_line_cannot_be_skipped_as_a_settled_fact(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    _ = record.write_bytes(b"{\n" + _START)
    with pytest.raises(SourceUnprovenError, match="malformed complete source row"):
        _ = read_jsonl(record, ZERO_CUT, end=None, budget=_BUDGET)


def test_large_prefix_continues_after_a_restart_and_after_more_bytes_arrive(
    tmp_path: Path,
) -> None:
    record = tmp_path / "provider.jsonl"
    _ = record.write_bytes(b'{"a":1}\n' * 6)
    budget = ReadBudget(128, 2, 20)
    cut = ZERO_CUT
    saved = None
    for expected in (16, 32, 48):
        batch = read_jsonl(
            record, cut, end=None, budget=budget, checkpoint=prefix_checkpoint(saved)
        )
        assert batch.cut.position == expected
        assert batch.checkpoint is not None and batch.checkpoint.complete
        saved = prefix_observation(batch.checkpoint, None)
        cut = batch.cut

    with record.open("ab") as handle:
        _ = handle.write(b'{"a":2}\n')
    for progress in (16, 32):
        batch = read_jsonl(
            record, cut, end=None, budget=budget, checkpoint=prefix_checkpoint(saved)
        )
        assert batch.cut == cut and not batch.candidates and batch.more
        assert batch.checkpoint is not None and batch.checkpoint.checked.position == progress
        saved = prefix_observation(batch.checkpoint, None)
    final = read_jsonl(record, cut, end=None, budget=budget, checkpoint=prefix_checkpoint(saved))
    assert [entry.data["a"] for entry in final.candidates] == [2]
    assert final.cut == pin_cut(record, 56, budget)


@pytest.mark.parametrize("replace_inode", [False, True])
def test_verification_checkpoint_cannot_hide_an_earlier_rewrite_after_restart(
    tmp_path: Path, replace_inode: bool
) -> None:
    record = tmp_path / "provider.jsonl"
    before = b'{"a":1}\n' * 6
    _ = record.write_bytes(before)
    budget = ReadBudget(128, 2, 20)
    anchor = pin_cut(record, 48, budget)
    with record.open("ab") as handle:
        _ = handle.write(b'{"a":2}\n')
    interrupted = read_jsonl(record, anchor, end=None, budget=budget)
    assert interrupted.checkpoint is not None and not interrupted.checkpoint.complete
    saved = prefix_observation(interrupted.checkpoint, None)

    if replace_inode:
        replacement = tmp_path / "replacement"
        _ = replacement.write_bytes(b'{"a":9}\n' + before[8:] + b'{"a":2}\n')
        _ = replacement.replace(record)
    else:
        with record.open("r+b") as update:
            _ = update.write(b'{"a":9}\n')
            _ = update.seek(0, 2)
            _ = update.write(b'{"a":3}\n')
    with pytest.raises(SourceUnprovenError, match="ordered source prefix"):
        _ = read_jsonl(record, anchor, end=None, budget=budget, checkpoint=prefix_checkpoint(saved))


def test_large_declared_extent_proves_all_rows_before_a_batch_can_settle(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    _ = record.write_bytes(b'{"a":1}\n' * 6)
    budget = ReadBudget(128, 2, 20)
    extent = pin_cut(record, 48, budget)
    initial = read_jsonl(
        record, ZERO_CUT, end=extent.position, end_anchor=extent.anchor_digest, budget=budget
    )
    assert initial.checkpoint is not None and not initial.checkpoint.complete
    second = read_jsonl(
        record,
        ZERO_CUT,
        end=extent.position,
        end_anchor=extent.anchor_digest,
        budget=budget,
        checkpoint=initial.checkpoint,
    )
    assert second.checkpoint is not None and not second.checkpoint.complete
    assert not initial.candidates and not second.candidates
    first_facts = read_jsonl(
        record,
        ZERO_CUT,
        end=extent.position,
        end_anchor=extent.anchor_digest,
        budget=budget,
        checkpoint=second.checkpoint,
    )
    assert len(first_facts.candidates) == 2 and first_facts.cut.position == 16
    assert first_facts.checkpoint is not None and first_facts.checkpoint.complete


def test_interrupted_prefix_recheck_rejects_a_file_moving_during_the_read(
    tmp_path: Path,
) -> None:
    record = tmp_path / "provider.jsonl"
    _ = record.write_bytes(b'{"a":1}\n' * 6)
    budget = ReadBudget(128, 2, 20)
    cut = pin_cut(record, 48, budget)
    with record.open("ab") as handle:
        _ = handle.write(b'{"a":2}\n')
    first_pass = read_jsonl(record, cut, end=None, budget=budget)
    assert first_pass.checkpoint is not None and not first_pass.checkpoint.complete

    with record.open("ab") as handle:
        _ = handle.write(b'{"a":3}\n')

    def change_during_read(offset: int, row: Mapping[str, object], raw: bytes) -> SourceCandidate:
        with record.open("ab") as handle:
            _ = handle.write(b'{"a":4}\n')
        return SourceCandidate(str(offset), offset, sha256(raw).hexdigest(), row)

    with pytest.raises(SourceUnprovenError, match="source changed while it was being read"):
        _ = read_jsonl(
            record,
            cut,
            end=None,
            budget=budget,
            checkpoint=first_pass.checkpoint,
            decode=change_during_read,
        )

    retry = read_jsonl(record, cut, end=None, budget=budget, checkpoint=first_pass.checkpoint)
    assert [item.data["a"] for item in retry.candidates] == [2, 3]
    assert retry.more
    finish = read_jsonl(record, retry.cut, end=None, budget=budget, checkpoint=retry.checkpoint)
    assert [item.data["a"] for item in finish.candidates] == [4, 4]
    assert finish.cut.position == record.stat().st_size
    assert not finish.more


def test_single_row_above_chunk_budget_advances_and_rechecks_within_row_ceiling(
    tmp_path: Path,
) -> None:
    record = tmp_path / "provider.jsonl"
    oversized = b'{"type":"tool_result","body":"' + b"x" * 600 + b'"}\n'
    tail = b'{"type":"done"}\n'
    _ = record.write_bytes(_START + oversized + tail)
    budget = ReadBudget(max_bytes=128, max_rows=4, max_prefix_bytes=128, max_row_bytes=1024)

    first = read_jsonl(record, ZERO_CUT, end=None, budget=budget)
    assert [entry.main_offset for entry in first.candidates] == [0]
    assert first.more

    second = read_jsonl(record, first.cut, end=None, budget=budget, checkpoint=first.checkpoint)
    assert [entry.main_offset for entry in second.candidates] == [len(_START)]
    assert second.cut.position == len(_START) + len(oversized)
    assert second.more

    third = read_jsonl(record, second.cut, end=None, budget=budget, checkpoint=second.checkpoint)
    assert [entry.main_offset for entry in third.candidates] == [len(_START) + len(oversized)]
    assert not third.more

    with record.open("ab") as handle:
        _ = handle.write(b'{"type":"after"}\n')
    checkpoint = None
    while True:
        rechecked = read_jsonl(record, third.cut, end=None, budget=budget, checkpoint=checkpoint)
        if rechecked.checkpoint is not None and not rechecked.checkpoint.complete:
            checkpoint = rechecked.checkpoint
            continue
        assert [entry.data["type"] for entry in rechecked.candidates] == ["after"]
        break

    too_big = b'{"type":"tool_result","body":"' + b"y" * 2048 + b'"}\n'
    with record.open("ab") as handle:
        _ = handle.write(too_big)
    with pytest.raises(RecordReadBudgetError, match="single complete source row"):
        checkpoint = None
        while True:
            step = read_jsonl(record, rechecked.cut, end=None, budget=budget, checkpoint=checkpoint)
            assert step.checkpoint is not None and not step.checkpoint.complete
            checkpoint = step.checkpoint


def test_incomplete_row_larger_than_chunk_budget_waits_for_newline(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    partial = b'{"type":"tool_result","body":"' + b"z" * 400 + b'"}'
    _ = record.write_bytes(partial)
    budget = ReadBudget(max_bytes=128, max_rows=4, max_prefix_bytes=128, max_row_bytes=1024)

    pending = read_jsonl(record, ZERO_CUT, end=None, budget=budget)
    assert pending.cut == ZERO_CUT
    assert pending.candidates == ()
    assert not pending.more

    with record.open("ab") as handle:
        _ = handle.write(b"\n")
    finished = read_jsonl(record, ZERO_CUT, end=None, budget=budget)
    assert len(finished.candidates) == 1
    assert finished.cut.position == len(partial) + 1
    assert not finished.more


def test_unbounded_prefix_budget_verifies_full_prefix_in_one_call_and_preserves_guards(
    tmp_path: Path,
) -> None:
    record = tmp_path / "provider.jsonl"
    initial = b"".join(f'{{"seq":{i},"pad":"{"x" * 90}"}}\n'.encode() for i in range(200))
    _ = record.write_bytes(initial)
    budget = ReadBudget(max_bytes=256, max_rows=4, max_prefix_bytes=None, max_row_bytes=1024)
    cut = pin_cut(record, len(initial), budget)
    stamp_before = probe(record)
    assert stamp_before is not None
    prior_complete = PrefixCheck(stamp_before, cut, cut, None)

    appended = b'{"seq":200}\n{"seq":201}\n'
    with record.open("ab") as handle:
        _ = handle.write(appended)

    batch = read_jsonl(record, cut, end=None, budget=budget, checkpoint=prior_complete)
    assert batch.checkpoint is not None and batch.checkpoint.complete
    assert [entry.data["seq"] for entry in batch.candidates] == [200, 201]
    assert not batch.more
    assert batch.cut == pin_cut(record, len(initial) + len(appended), budget)

    replacement = tmp_path / "replaced.jsonl"
    _ = replacement.write_bytes(initial + appended + b'{"seq":202}\n')
    _ = replacement.replace(record)
    replaced = read_jsonl(record, batch.cut, end=None, budget=budget, checkpoint=batch.checkpoint)
    assert replaced.checkpoint is not None and replaced.checkpoint.complete
    assert [entry.data["seq"] for entry in replaced.candidates] == [202]

    mutated = initial.replace(b'"seq":0', b'"seq":9', 1) + appended + b'{"seq":202}\n'
    _ = record.write_bytes(mutated)
    with pytest.raises(SourceUnprovenError, match="ordered source prefix"):
        _ = read_jsonl(record, batch.cut, end=None, budget=budget, checkpoint=batch.checkpoint)

    oversized = b'{"seq":999,"pad":"' + b"y" * 2048 + b'"}\n'
    _ = record.write_bytes(initial + appended + oversized)
    with pytest.raises(RecordReadBudgetError, match="single complete source row"):
        _ = read_jsonl(record, batch.cut, end=None, budget=budget, checkpoint=batch.checkpoint)


def test_extend_jsonl_anchor_matches_line_sha256_chain_across_edge_cases() -> None:
    def reference(anchor: str, data: bytes) -> str:
        digest = bytes.fromhex(anchor)
        for line in data.split(b"\n")[:-1]:
            digest = sha256(digest + sha256(line + b"\n").digest()).digest()
        return digest.hex()

    for sample in (
        b"",
        b"partial-without-newline",
        b"\n",
        b"\n\n",
        b'{"a":1}\n{"b":2}\ntrailing',
        b'{"a":1}\n{"b":2}\n',
    ):
        assert extend_jsonl_anchor(ZERO_CUT.anchor_digest, sample) == reference(
            ZERO_CUT.anchor_digest, sample
        )


@pytest.mark.parametrize(
    ("harness", "identity_fields", "rewritten_fields"),
    [
        ("claude_code", b'"uuid":"row-1"', b'"uuid":"row-1"'),
        ("codex", b'"ordinal":8', b'"ordinal":8'),
        (
            "codex",
            b'"type":"response_item","ordinal":8,"payload":{"type":"message","id":"msg-1"}',
            b'"type":"response_item","ordinal":9,"payload":{"type":"message","id":"msg-1"}',
        ),
        (
            "antigravity",
            b'"step_index":8,"type":"GENERIC","created_at":"2026-12-11","status":"RUNNING"',
            b'"step_index":8,"type":"GENERIC","created_at":"2026-12-11","status":"DONE"',
        ),
    ],
)
def test_reanchor_uses_identity_when_the_final_committed_row_was_rewritten(
    tmp_path: Path, harness: str, identity_fields: bytes, rewritten_fields: bytes
) -> None:
    record = tmp_path / "provider.jsonl"
    original = b"{" + identity_fields + b',"value":"old"}\n'
    rewritten = b"{" + rewritten_fields + b',"value":"longer changed"}\n'
    _ = record.write_bytes(original)
    batch = read_jsonl(record, ZERO_CUT, end=None, budget=ReadBudget(512, 8))
    [row] = batch.candidates
    identity = record_identity(harness, row.data)
    assert identity is not None
    witness = RowWitness(identity, row.content_digest, 0)

    _ = record.write_bytes(rewritten + b'{"value":"new"}\n')
    request = ReanchorRequest(batch.cut, (0, ZERO_CUT.anchor_digest), 0, ())
    recovered, _ = reanchor_record(
        record, request, harness, (witness,), ReadBudget(512, 8), "prefix changed"
    )
    assert recovered.repair is not None
    assert recovered.repair.anchor == ZERO_CUT
    assert [candidate.data["value"] for candidate in recovered.candidates] == ["new"]


def test_reanchor_keeps_fresh_reply_before_replayed_old_anchor(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    old = b'{"uuid":"old","type":"assistant"}\n'
    reply = b'{"uuid":"new","type":"assistant"}\n'
    budget = ReadBudget(512, 8)
    _ = record.write_bytes(old)
    before = read_jsonl(record, ZERO_CUT, end=None, budget=budget)
    [witness] = before.candidates
    request = ReanchorRequest(before.cut, (0, ZERO_CUT.anchor_digest), 0, ())

    _ = record.write_bytes(b"\x00" * (len(old) - 1) + b"\n" + reply + old)
    after, _ = reanchor_record(
        record,
        request,
        "claude_code",
        [RowWitness("0", witness.content_digest, 0)],
        budget,
        "prefix changed",
    )
    assert [row.data["uuid"] for row in after.candidates] == ["new"]
    assert after.cut.position == record.stat().st_size


def test_reanchor_defers_ambiguous_digest_without_record_identity(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    row = b'{"type":"side-record"}\n'
    delimiter = b'{"uuid":"proven"}\n'
    budget = ReadBudget(512, 8)
    _ = record.write_bytes(row + row + delimiter)
    before = read_jsonl(record, ZERO_CUT, end=None, budget=budget)
    witnesses = [
        RowWitness(item.key, item.content_digest, int(item.key)) for item in before.candidates
    ]
    request = ReanchorRequest(before.cut, (0, ZERO_CUT.anchor_digest), 0, ())
    _ = record.write_bytes(delimiter + b'{"uuid":"fresh"}\n' + row + row)

    with pytest.raises(SourceUnprovenError, match=r"ambiguous.*digest"):
        _ = reanchor_record(record, request, "claude_code", witnesses, budget, "prefix changed")


def test_reanchor_stops_before_first_unprocessed_fresh_row(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    opening = b'{"ordinal":1}\n'
    legacy = b'{"type":"legacy-event"}\n'
    fresh1 = b'{"ordinal":100}\n'
    fresh2 = b'{"ordinal":101}\n'
    budget = ReadBudget(512, 8)
    _ = record.write_bytes(opening + legacy)
    old = read_jsonl(record, ZERO_CUT, end=None, budget=budget)
    witnesses = [RowWitness(row.key, row.content_digest, int(row.key)) for row in old.candidates]
    request = ReanchorRequest(old.cut, (0, ZERO_CUT.anchor_digest), 0, ())
    _ = record.write_bytes(opening + fresh1 + fresh2 + legacy)

    first, _ = reanchor_record(
        record, request, "codex", witnesses, ReadBudget(512, 1), "prefix changed"
    )
    assert first.more
    assert first.cut.position == len(opening + fresh1)
    assert [row.data["ordinal"] for row in first.candidates] == [100]
    assert first.repair is not None
    assert any(
        digest == witnesses[-1].content_digest and offset == len(opening + fresh1 + fresh2)
        for _, digest, offset in first.repair.recovered_facts
    )


def test_reanchor_can_prove_repeated_bytes_in_the_ordered_prefix(tmp_path: Path) -> None:
    record = tmp_path / "provider.jsonl"
    repeated = b'{"type":"legacy-event"}\n'
    old = b'{"ordinal":1,"value":"before"}\n'
    new = old.replace(b"before", b"after")
    reply = b'{"ordinal":2}\n'
    budget = ReadBudget(512, 8)
    _ = record.write_bytes(repeated + repeated + old)
    saved = read_jsonl(record, ZERO_CUT, end=None, budget=budget)
    first, second, tail = saved.candidates
    identity = record_identity("codex", tail.data)
    assert identity is not None
    witnesses = (
        RowWitness(first.key, first.content_digest, 0),
        RowWitness(second.key, second.content_digest, len(repeated)),
        RowWitness(identity, tail.content_digest, 2 * len(repeated)),
    )
    _ = record.write_bytes(repeated + repeated + new + reply)
    request = ReanchorRequest(saved.cut, (0, ZERO_CUT.anchor_digest), 0, ())
    batch, _ = reanchor_record(record, request, "codex", witnesses, budget, "prefix changed")
    assert batch.repair is not None
    assert batch.repair.anchor.position == 2 * len(repeated)
    assert [row.data["ordinal"] for row in batch.candidates] == [2]


@pytest.mark.parametrize(
    "missing_proof", ["replayed-pair", "one-witness", "inherited-range", "changed-sealed-tail"]
)
def test_antigravity_preserves_the_floor_without_contiguous_owned_witnesses(
    tmp_path: Path, missing_proof: str
) -> None:
    record = tmp_path / "provider.jsonl"
    previous = b'{"step_index":2141,"content":"previous epoch"}\n'
    owned = b'{"step_index":2142}\n{"step_index":2143}\n{"step_index":2144}\n'
    fresh = b'{"step_index":2204}\n'
    _ = record.write_bytes(previous + owned)
    floor = pin_cut(record, len(previous), _BUDGET)
    old = read_jsonl(record, floor, end=None, budget=_BUDGET)
    witnesses = [RowWitness(row.key, row.content_digest, int(row.key)) for row in old.candidates]
    inherited = old.cut if missing_proof == "inherited-range" else floor
    request = ReanchorRequest(
        old.cut,
        (floor.position, floor.anchor_digest),
        inherited.position,
        (),
        inherited.position,
        inherited.anchor_digest,
    )
    rewritten = previous.replace(b"previous epoch", b"previous epoch expanded")
    suffix = fresh + owned if missing_proof == "replayed-pair" else owned + fresh
    if missing_proof == "changed-sealed-tail":
        suffix = suffix.replace(b"2144", b"9999")
    _ = record.write_bytes(rewritten + suffix)
    if missing_proof == "one-witness":
        del witnesses[1:]
    with pytest.raises(SourceUnprovenError):
        _ = reanchor_record(record, request, "antigravity", witnesses, _BUDGET, "prefix changed")


@pytest.mark.parametrize("mismatch", ["position", "ordinal"])
def test_moved_floor_must_reach_the_saved_position_and_ordinal(
    tmp_path: Path, mismatch: str
) -> None:
    record = tmp_path / "provider.jsonl"
    previous = b'{"step_index":9,"value":"previous"}\n'
    sealed = b'{"step_index":10}\n{"step_index":11}\n'
    fresh = b'{"step_index":12}\n'
    _ = record.write_bytes(previous + sealed)
    floor = pin_cut(record, len(previous), _BUDGET)
    old = read_jsonl(record, floor, end=None, budget=_BUDGET)
    witnesses = [RowWitness(row.key, row.content_digest, int(row.key)) for row in old.candidates]
    saved = SourceCut(
        old.cut.position + int(mismatch == "position"), old.cut.ordinal, old.cut.anchor_digest
    )
    request = ReanchorRequest(
        saved,
        (floor.position, floor.anchor_digest),
        floor.position,
        (),
        floor.position,
        floor.anchor_digest,
    )
    rewritten = previous.replace(b"previous", b"previous expanded")
    prefix = b"{}\n" + rewritten if mismatch == "ordinal" else rewritten
    _ = record.write_bytes(prefix + sealed + fresh)
    with pytest.raises(SourceUnprovenError, match="does not prove its epoch floor"):
        _ = reanchor_record(record, request, "antigravity", witnesses, _BUDGET, "prefix changed")
