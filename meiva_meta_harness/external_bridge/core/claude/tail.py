"""Read a Claude Code JSONL record as it grows."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from os import stat_result
from pathlib import Path

from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    Block,
    RecordFile,
    RecordReadBudgetError,
)

_ANCHOR_BYTES = 4096


def _file_id(stat: stat_result) -> str:
    return f"{stat.st_dev}:{stat.st_ino}"


def _changed(before: stat_result, after: stat_result) -> bool:
    return (_file_id(before), before.st_size, before.st_mtime_ns) != (
        _file_id(after),
        after.st_size,
        after.st_mtime_ns,
    )


def _anchor(path: Path, offset: int) -> str:
    with path.open("rb") as stream:
        size = min(offset, _ANCHOR_BYTES)
        _ = stream.seek(offset - size)
        return sha256(stream.read(size)).hexdigest()


def _read_block_at(path: Path, offset: int, bound: int) -> Block:
    record = RecordFile(path)
    width = min(BLOCK_BYTES, bound - offset)
    block = record.rows_forward(offset, width)
    if block.end == offset and bound > offset + width:
        block = record.rows_forward(offset, min(MAX_BLOCK_BYTES, bound - offset))
    if block.end == offset and bound - offset >= MAX_BLOCK_BYTES:
        raise RecordReadBudgetError("A Claude transcript row exceeds the read limit")
    return block


@dataclass(slots=True)
class RecordTail:
    """The read position in one record file."""

    path: Path
    offset: int = field(default=0, init=False)
    _file_id: str = field(default="", init=False)
    _anchor: str = field(default="", init=False)

    def replaced(self, stat: stat_result) -> bool:
        """Whether the bytes already read are no longer the start of the file."""
        if not self._file_id or self.offset == 0:
            return False
        if self._file_id != _file_id(stat) or stat.st_size < self.offset:
            return True
        return _anchor(self.path, self.offset) != self._anchor

    def next_block(self, before: stat_result) -> Block | None:
        """The next block of complete rows up to the size in `before`, and move past it.
        None, without moving, when the file changed during the read."""
        block = _read_block_at(self.path, self.offset, before.st_size)
        anchor = _anchor(self.path, block.end)
        if _changed(before, self.path.stat()):
            return None
        self.offset, self._file_id, self._anchor = block.end, _file_id(before), anchor
        return block

    def reset(self) -> None:
        self.offset, self._file_id, self._anchor = 0, "", ""
