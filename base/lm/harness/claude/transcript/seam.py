import json
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.transcript.parse import is_bookkeeping
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES


@dataclass(frozen=True, slots=True)
class LocatedRow:
    uuid: str | None
    start: int
    end: int
    digest: str
    normalized_digest: str


@dataclass(frozen=True, slots=True)
class RecordSeam:
    uuid: str
    old_witness: LocatedRow
    old_end: int
    new_end: int
    retained_tail_rows: int
    mapped_rows: tuple[tuple[LocatedRow, LocatedRow], ...]


def _row_uuid(row: Mapping[str, object]) -> str | None:
    uid = row.get("uuid")
    return uid if isinstance(uid, str) and uid else None


def _rows(path: Path, old_cwd: bytes, new_cwd: bytes) -> Iterator[LocatedRow]:
    start = 0
    with path.open("rb") as stream:
        while raw := stream.readline(MAX_BLOCK_BYTES + 1):
            end = start + len(raw)
            if len(raw) > MAX_BLOCK_BYTES:
                raise ValueError("A transcript row exceeds the proof budget")
            if not raw.rstrip(b"\n").strip(b"\0"):
                start = end
                continue
            if not raw.endswith(b"\n"):
                raise ValueError("A transcript ends in a partial provider row")
            normalized = raw.replace(old_cwd, new_cwd)
            row = object_of(json.loads, normalized)
            if is_object_dict(row) and not is_bookkeeping(row.get("type")):
                yield LocatedRow(
                    _row_uuid(row),
                    start,
                    end,
                    sha256(raw).hexdigest(),
                    sha256(normalized).hexdigest(),
                )
            start = end


def _committed_witness(rows: list[LocatedRow], cut: int) -> tuple[str, LocatedRow]:
    if not rows or rows[-1].end != cut or (uuid := rows[-1].uuid) is None:
        raise ValueError("The committed cut must end on a provider row with a UUID")
    return uuid, rows[-1]


def _target_witness_index(rows: list[LocatedRow], uuid: str) -> int:
    matches = [index for index, row in enumerate(rows) if row.uuid == uuid]
    if len(matches) != 1:
        raise ValueError("The seam UUID must occur exactly once in the target record")
    return matches[0]


def prove_record_seam(
    old: Path,
    current: Path,
    *,
    committed_end: int,
    old_cwd: str,
    new_cwd: str,
    required_digests: Collection[str] = (),
) -> RecordSeam:
    source = list(_rows(old, old_cwd.encode(), new_cwd.encode()))
    before = [row for row in source if row.end <= committed_end]
    uuid, anchor = _committed_witness(before, committed_end)
    target = list(_rows(current, new_cwd.encode(), new_cwd.encode()))
    index = _target_witness_index(target, uuid)
    if [row.normalized_digest for row in before] != [
        row.normalized_digest for row in target[: index + 1]
    ]:
        raise ValueError("Relevant rows before the seam differ beyond the allowed path rewrite")
    after = source[len(before) :]
    overlap = target[index + 1 : index + 1 + len(after)]
    if [row.normalized_digest for row in after] != [row.normalized_digest for row in overlap]:
        raise ValueError("Uncommitted source rows are missing or changed after the seam")
    mapped = tuple(
        (left, right)
        for left, right in zip(source, target, strict=False)
        if left.digest in required_digests
    )
    return RecordSeam(uuid, anchor, committed_end, target[index].end, len(after), mapped)
