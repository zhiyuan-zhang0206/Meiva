from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, BinaryIO, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from base.host.atomic_io import write_text_atomic
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.log import logger
from meiva_meta_harness.harness.antigravity.timing import timing_key
from meiva_meta_harness.harness.antigravity.trajectory import Trajectory

MAX_SIDECAR_BYTES = 8 * 1024 * 1024
_MAX_ROW_BYTES = 16 * 1024 * 1024
_SCAN_CHUNK_BYTES = 64 * 1024


class Measurement(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    ms: int | None = Field(ge=0, le=9_007_199_254_740_991)


class TimingRecord(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    version: Literal[1] = 1
    total: int = Field(ge=0)
    device: int
    inode: int
    size: int = Field(ge=0)
    modified_ns: int
    native_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    entries: dict[Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)$")], Measurement]


def timing_path(record: Path) -> Path:
    return record.with_name("meiva-thinking-timing.json")


def _record_matches(stat: os.stat_result, data: TimingRecord, *, allow_growth: bool) -> bool:
    if data.inode != stat.st_ino or stat.st_size < data.size:
        return False
    if stat.st_size == data.size and stat.st_mtime_ns != data.modified_ns:
        return False
    return allow_growth or stat.st_size == data.size


def _drop_colliding_appended_entries(
    record: Path, data: TimingRecord, *, max_growth_bytes: int | None
) -> TimingRecord:
    colliding = _appended_identities(record, from_size=data.size, max_growth_bytes=max_growth_bytes)
    if not colliding:
        return data
    kept = {pos: value for pos, value in data.entries.items() if value.fingerprint not in colliding}
    return data if len(kept) == len(data.entries) else data.model_copy(update={"entries": kept})


def _validate_loaded_timings(
    record: Path, data: TimingRecord, *, allow_growth: bool, max_growth_bytes: int | None
) -> TimingRecord | None:
    stat = record.stat()
    if not _record_matches(stat, data, allow_growth=allow_growth):
        return None
    if len({value.fingerprint for value in data.entries.values()}) != len(data.entries):
        raise_invalid_identity()
    if any(int(pos) >= data.size for pos in data.entries):
        return None
    if stat.st_size > data.size and data.entries:
        return _drop_colliding_appended_entries(record, data, max_growth_bytes=max_growth_bytes)
    return data


def decode_timings(
    record: Path,
    raw: bytes,
    *,
    allow_growth: bool,
    max_growth_bytes: int | None = None,
) -> TimingRecord | None:
    if len(raw) > MAX_SIDECAR_BYTES:
        _oversized()
    data = TimingRecord.model_validate(object_of(json.loads, raw, object_pairs_hook=_unique_object))
    return _validate_loaded_timings(
        record, data, allow_growth=allow_growth, max_growth_bytes=max_growth_bytes
    )


def measurement_for_row(
    data: TimingRecord, offset: int, row: Mapping[str, object]
) -> Measurement | None:
    value = data.entries.get(str(offset)) if offset < data.size else None
    if value is None:
        return None
    key = timing_key(row.get("step_index"), row.get("created_at"), row.get("thinking"))
    return value if value.fingerprint == key else None


def load_timings(record: Path, *, allow_growth: bool = False) -> TimingRecord | None:
    try:
        with timing_path(record).open("rb") as handle:
            raw = handle.read(MAX_SIDECAR_BYTES + 1)
        return decode_timings(record, raw, allow_growth=allow_growth)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, ValidationError) as exc:
        logger.warning(
            "native timing sidecar is unreadable; record timing remains unknown ({})",
            type(exc).__name__,
            event="harness_timing_unreadable",
        )
        return None


# meiva:note
# A flock serializes collectors, atomic replacement publishes one complete revision, and a smaller
# native snapshot never replaces a newer one. Only digests, byte offsets and measured milliseconds
# are persisted. Duplicate row identities invalidate timing instead of selecting a convenient row.
# meiva:link meiva_meta_harness/harness/antigravity/docs/antigravity.md
def store_timings(record: Path, trajectory: Trajectory) -> None:
    try:
        with timing_path(record).with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _store(record, trajectory)
    except (OSError, ValueError) as exc:
        logger.warning(
            "native timing could not be collected; provider execution is unchanged ({})",
            type(exc).__name__,
            event="harness_timing_collection_failed",
        )


def _store(record: Path, trajectory: Trajectory) -> None:
    old = load_timings(record, allow_growth=True)
    native = _native_facts(trajectory)
    invalid = [step.index for step in trajectory.steps if step.invalid_thinking_duration]
    native_hash = hashlib.sha256(json.dumps([native, invalid], sort_keys=True).encode()).hexdigest()
    stat = record.stat()
    stale = old is not None and trajectory.num_steps < old.total
    if _unchanged(old, stat, native_hash, trajectory.num_steps):
        return
    if invalid and not stale:
        logger.warning(
            "native timing collection: invalid terminal thinkingDuration",
            event="harness_timing_collection_failed",
        )
    if stale and old is not None:
        native = {}
        native_hash = old.native_hash
    found = row_identities(record)
    entries, ambiguous = _merge_measurements(old, found, native)
    if ambiguous:
        logger.warning(
            "native reasoning timing has {count} ambiguous record identities",
            count=ambiguous,
            event="harness_timing_ambiguous",
        )
    after = record.stat()
    if (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        return
    data = TimingRecord(
        total=max(trajectory.num_steps, 0 if old is None else old.total),
        native_hash=native_hash,
        modified_ns=stat.st_mtime_ns,
        device=stat.st_dev,
        inode=stat.st_ino,
        size=stat.st_size,
        entries=entries,
    )
    encoded = data.model_dump_json()
    if len(encoded.encode()) > MAX_SIDECAR_BYTES:
        raise ValueError("timing sidecar exceeds its byte limit")
    if old != data:
        write_text_atomic(timing_path(record), encoded, mode=0o600)


def _oversized() -> None:
    raise ValueError("timing sidecar exceeds its byte limit")


def row_identities(record: Path) -> dict[str, int | None]:
    found: dict[str, int | None] = {}
    with record.open("rb") as handle:
        while True:
            offset = handle.tell()
            line = handle.readline(_MAX_ROW_BYTES + 1)
            if not line:
                break
            if len(line) > _MAX_ROW_BYTES:
                raise ValueError("native record row exceeds timing collector limit")
            if not line.endswith(b"\n"):
                break
            row = object_of(json.loads, line)
            if not is_object_dict(row) or row.get("type") != "PLANNER_RESPONSE":
                continue
            key = timing_key(row.get("step_index"), row.get("created_at"), row.get("thinking"))
            if key is not None:
                found[key] = None if key in found else offset
    return found


def _line_start_at_or_before(handle: BinaryIO, offset: int, max_bytes: int) -> int:
    if offset <= 0:
        return 0
    _ = handle.seek(offset - 1)
    if handle.read(1) == b"\n":
        return offset
    pos = offset - 1
    scanned = 0
    while pos > 0 and scanned < max_bytes:
        low = max(0, pos - min(_SCAN_CHUNK_BYTES, max_bytes - scanned))
        _ = handle.seek(low)
        chunk = handle.read(pos - low)
        cut = chunk.rfind(b"\n")
        if cut >= 0:
            return low + cut + 1
        scanned += len(chunk)
        pos = low
    if pos == 0:
        return 0
    raise ValueError("native record row exceeds timing collector limit")


def _appended_identities(record: Path, *, from_size: int, max_growth_bytes: int | None) -> set[str]:
    found: set[str] = set()
    with record.open("rb") as handle:
        end = os.fstat(handle.fileno()).st_size
        available = _MAX_ROW_BYTES
        if max_growth_bytes is not None:
            available = min(available, max_growth_bytes - (end - from_size))
            if available < 0:
                raise ValueError("timing source growth exceeds the read budget")
        start = _line_start_at_or_before(handle, from_size, available)
        _ = handle.seek(start)
        while handle.tell() < end:
            line = handle.readline(min(_MAX_ROW_BYTES + 1, end - handle.tell()))
            if not line:
                break
            if len(line) > _MAX_ROW_BYTES:
                raise ValueError("native record row exceeds timing collector limit")
            if not line.endswith(b"\n"):
                break
            row = object_of(json.loads, line)
            if not is_object_dict(row) or row.get("type") != "PLANNER_RESPONSE":
                continue
            key = timing_key(row.get("step_index"), row.get("created_at"), row.get("thinking"))
            if key is not None:
                found.add(key)
    return found


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise_invalid_identity()
        result[key] = value
    return result


def raise_invalid_identity() -> None:
    raise ValueError("timing sidecar has duplicate identities")


def _native_facts(trajectory: Trajectory) -> dict[str, int]:
    return {
        step.timing_key: step.thinking_ms
        for step in trajectory.steps
        if step.timing_key is not None and step.thinking_ms is not None
    }


def _unchanged(
    old: TimingRecord | None, stat: os.stat_result, native_hash: str, total: int
) -> bool:
    return (
        old is not None
        and old.size == stat.st_size
        and old.modified_ns == stat.st_mtime_ns
        and (total < old.total or (old.native_hash == native_hash and old.total == total))
    )


def _merge_measurements(
    old: TimingRecord | None,
    found: dict[str, int | None],
    native: dict[str, int],
) -> tuple[dict[str, Measurement], int]:
    entries = (
        {}
        if old is None
        else {
            pos: value
            for pos, value in old.entries.items()
            if found.get(value.fingerprint) == int(pos)
        }
    )
    ambiguous = sum(offset is None for offset in found.values())
    for key, offset in found.items():
        if offset is None or key not in native:
            continue
        value = Measurement(fingerprint=key, ms=native[key])
        previous = entries.get(str(offset))
        if previous is not None and previous.fingerprint == key and previous.ms != value.ms:
            ambiguous += 1
            value = Measurement(fingerprint=key, ms=None)
        entries[str(offset)] = value
    return entries, ambiguous
