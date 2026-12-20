from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG

from zstandard import ZstdError

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.harness.session.evidence.model import Indeterminate
from meiva_meta_harness.harness.session.transcript.record_file import (
    RecordReadBudgetError,
    decode_zstd_record,
)

# meiva:link meiva_meta_harness/harness/docs/input-output-evidence.md


@dataclass(frozen=True, slots=True)
class RecordRow:
    offset: int
    end: int
    fields: Mapping[str, object]


def file_signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_bytes(path: Path, max_bytes: int) -> bytes | Indeterminate:
    if max_bytes <= 0:
        return Indeterminate("over_budget")
    try:
        before = path.stat()
        if not S_ISREG(before.st_mode):
            return Indeterminate("unreadable")
        if before.st_size > max_bytes:
            return Indeterminate("over_budget")
        with path.open("rb") as handle:
            if file_signature(before) != file_signature(os.fstat(handle.fileno())):
                return Indeterminate("source_changed")
            data = handle.read(before.st_size)
            if file_signature(before) != file_signature(os.fstat(handle.fileno())):
                return Indeterminate("source_changed")
        if file_signature(before) != file_signature(path.stat()) or len(data) != before.st_size:
            return Indeterminate("source_changed")
    except OSError:
        return Indeterminate("unreadable")
    return data


def json_object(data: bytes) -> dict[str, object]:
    value = object_of(json.loads, data)
    if not is_object_dict(value):
        raise ValueError("Expected a JSON object")
    return value


def jsonl_rows(data: bytes) -> tuple[RecordRow, ...] | Indeterminate:
    if data and not data.endswith(b"\n"):
        return Indeterminate("unsealed")
    rows: list[RecordRow] = []
    offset = 0
    try:
        for line in data.splitlines(keepends=True):
            end = offset + len(line)
            rows.append(RecordRow(offset, end, json_object(line)))
            offset = end
    except (ValueError, RecursionError):
        return Indeterminate("unreadable")
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class RecordSnapshot:
    rows: tuple[RecordRow, ...]


def read_record(
    path: Path | None, *, max_bytes: int, compressed: bool = False
) -> RecordSnapshot | Indeterminate:
    if path is None:
        return Indeterminate("unreadable")
    data = read_bytes(path, max_bytes)
    if isinstance(data, Indeterminate):
        return data
    if compressed:
        try:
            data = decode_zstd_record(data, max_bytes)
        except RecordReadBudgetError:
            return Indeterminate("over_budget")
        except ZstdError:
            return Indeterminate("unreadable")
    rows = jsonl_rows(data)
    return rows if isinstance(rows, Indeterminate) else RecordSnapshot(rows)
