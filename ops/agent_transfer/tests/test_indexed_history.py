from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
import zstandard

from base.agents.history.transcript_timeline.record.fork_floor import (
    read_fork_floor,
    write_fork_floor,
)
from base.lm.harness.antigravity.timing_store import (
    Measurement,
    TimingRecord,
    load_timings,
    timing_path,
)
from base.lm.harness.antigravity.transcript.input_store import (
    InputBindingLocation,
    inputs_path,
    load_ledger,
    publish_input_locations,
)
from base.lm.harness.session.transcript.record_file import extend_jsonl_anchor
from ops.agent_transfer.errors import WorkspaceTransferConflictError
from ops.agent_transfer.history import (
    collect_historical_records,
    read_historical_part,
    stage_historical_records,
)
from ops.rpc_schemas.transfer import HISTORY_PART_BYTES, HistoricalRecordSource, HistoryPartRequest

_COPY_ID = "a" * 32
_START = sha256(b"").hexdigest()


def test_antigravity_archive_preserves_reanchors_revocations_and_fork_floor(tmp_path: Path) -> None:
    record = tmp_path / "transcript_full.jsonl"
    original = b'{"cwd":"/source/with/a/different/length"}\n'
    _ = record.write_bytes(original)
    ledger_path = inputs_path(record)
    _ = ledger_path.write_bytes(b"")
    locations = [
        InputBindingLocation("revoked", 5, None, None),
        InputBindingLocation("shifted", 10, 4, "a" * 64),
    ]
    _ = publish_input_locations(ledger_path, locations)
    floor_path = tmp_path / "source.floor"
    write_fork_floor(floor_path, session_id="earlier", floor=4)
    stat = record.stat()
    timing = TimingRecord(
        total=1,
        device=stat.st_dev,
        inode=stat.st_ino,
        size=stat.st_size,
        modified_ns=stat.st_mtime_ns,
        native_hash="b" * 64,
        entries={"0": Measurement(fingerprint="c" * 64, ms=12)},
    )
    _ = timing_path(record).write_text(timing.model_dump_json())
    source = HistoricalRecordSource(
        binding_id=uuid4(),
        revision=2,
        harness="antigravity",
        session_id="earlier",
        record_revision="after-reanchor",
        locator=str(record),
        epoch_start=0,
        start_anchor_digest=_START,
        handoff_end=0,
        handoff_anchor_digest=_START,
        complete_position=len(original),
        anchor_digest=extend_jsonl_anchor(_START, original),
        clone_floor_ref=str(floor_path),
        timing_locator=str(timing_path(record)),
        input_locator=str(ledger_path),
    )

    snapshots = collect_historical_records([source])

    def fetch(part: HistoryPartRequest) -> bytes:
        return read_historical_part([source], part)

    [move] = stage_historical_records(tmp_path / "target", _COPY_ID, snapshots, fetch)
    path = Path(move.locator)
    assert path.read_bytes() == original
    assert move.input_locator == str(inputs_path(path))
    assert move.timing_locator == str(timing_path(path))
    assert load_ledger(inputs_path(path)).locations == tuple(locations)
    assert move.clone_floor_ref is not None
    assert read_fork_floor(Path(move.clone_floor_ref), session_id="earlier") == 4
    restored_timing = load_timings(path)
    assert restored_timing is not None
    assert restored_timing.entries == timing.entries

    assert stage_historical_records(tmp_path / "target", _COPY_ID, snapshots, None) == [move]
    assert move.timing_locator is not None
    stale_timing = Path(move.timing_locator)
    stale_timing.chmod(0o600)
    with pytest.raises(WorkspaceTransferConflictError, match="already staged"):
        _ = stage_historical_records(tmp_path / "target", _COPY_ID, snapshots, None)
    stale_timing.chmod(0o400)
    Path(move.clone_floor_ref).unlink()
    with pytest.raises(WorkspaceTransferConflictError, match="already staged"):
        _ = stage_historical_records(tmp_path / "target", _COPY_ID, snapshots, None)


def test_codex_archive_can_copy_a_rollout_that_was_compressed_after_binding(tmp_path: Path) -> None:
    plain = tmp_path / "rollout-earlier.jsonl"
    packed = plain.with_suffix(".jsonl.zst")
    original = b'{"type":"event_msg"}\n'
    _ = packed.write_bytes(zstandard.compress(original))
    source = _codex_source(plain, original)

    snapshots = collect_historical_records([source])

    def fetch(part: HistoryPartRequest) -> bytes:
        return read_historical_part([source], part)

    [move] = stage_historical_records(tmp_path / "target", _COPY_ID, snapshots, fetch)
    assert Path(move.locator).suffix == ".zst"
    assert zstandard.decompress(Path(move.locator).read_bytes()) == original
    first_stat = Path(move.locator).stat()
    assert stage_historical_records(tmp_path / "target", _COPY_ID, snapshots, fetch) == [move]
    assert Path(move.locator).stat().st_ino == first_stat.st_ino
    _ = packed.write_bytes(zstandard.compress(original + b"{}\n"))
    different = collect_historical_records([source])
    with pytest.raises(WorkspaceTransferConflictError, match="already staged"):
        _ = stage_historical_records(tmp_path / "target", _COPY_ID, different, fetch)
    assert zstandard.decompress(Path(move.locator).read_bytes()) == original
    [snapshot] = collect_historical_records([source.model_copy(update={"locator": move.locator})])
    assert snapshot == snapshots[0].model_copy(update={"source": snapshot.source})


@pytest.mark.parametrize("alteration", ["equally-long", "truncated", "undecodable"])
def test_codex_archive_requires_the_committed_uncompressed_anchor(
    tmp_path: Path, alteration: str
) -> None:
    original = b'{"type":"event_msg"}\n'
    changed = {
        "equally-long": zstandard.compress(original.replace(b"event", b"other")),
        "truncated": zstandard.compress(original[:-1]),
        "undecodable": b"invalid zstd",
    }[alteration]
    path = tmp_path / "rollout-earlier.jsonl.zst"
    _ = path.write_bytes(changed)
    source = _codex_source(path, original)
    with pytest.raises(WorkspaceTransferConflictError):
        _ = collect_historical_records([source])

    _ = path.write_bytes(zstandard.compress(original))
    [snapshot] = collect_historical_records([source])
    different = tmp_path / "different.jsonl.zst"
    _ = different.write_bytes(changed)
    from ops.agent_transfer.history_parts import describe_history_file

    altered = snapshot.model_copy(update={"files": {"record": describe_history_file(different)}})
    target = tmp_path / "target"
    with pytest.raises(WorkspaceTransferConflictError):
        _ = stage_historical_records(target, _COPY_ID, [altered], lambda _part: changed)
    assert not any(target.rglob("snapshot.sha256"))


def test_interrupted_history_copies_resume_from_checked_parts(tmp_path: Path) -> None:
    row = b'{"type":"event_msg"}\n'
    record = tmp_path / "earlier.jsonl"
    original = row + b"x" * (HISTORY_PART_BYTES * 2)
    _ = record.write_bytes(original)
    source = _codex_source(record, row)
    snapshots = collect_historical_records([source])
    requested: list[int] = []

    def interrupted(part: HistoryPartRequest) -> bytes:
        requested.append(part.index)
        if part.index == 1:
            raise OSError("link interrupted")
        return read_historical_part([source], part)

    with pytest.raises(OSError, match="link interrupted"):
        _ = stage_historical_records(tmp_path / "target", _COPY_ID, snapshots, interrupted)
    assert requested == [0, 1]

    requested.clear()

    def resume(part: HistoryPartRequest) -> bytes:
        requested.append(part.index)
        return read_historical_part([source], part)

    [move] = stage_historical_records(tmp_path / "target", _COPY_ID, snapshots, resume)
    assert requested == [1, 2]
    assert Path(move.locator).read_bytes() == original


def _codex_source(path: Path, original: bytes) -> HistoricalRecordSource:
    return HistoricalRecordSource(
        binding_id=uuid4(),
        revision=1,
        harness="codex",
        session_id="earlier",
        record_revision="initial",
        locator=str(path),
        epoch_start=0,
        start_anchor_digest=_START,
        handoff_end=0,
        handoff_anchor_digest=_START,
        complete_position=len(original),
        anchor_digest=extend_jsonl_anchor(_START, original),
        clone_floor_ref=None,
        timing_locator=None,
        input_locator=None,
    )
