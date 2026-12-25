from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from bisect import bisect_left
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from io import BufferedReader
from os import fstat
from pathlib import Path
from threading import Event

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.acp import (
    Evidence,
    PlannerRowCodec,
    UnrecognisedError,
    classify_system_message,
    planner_block_key,
)
from base.lm.harness.antigravity.transcript.input_store import (
    MAX_SCAN_BYTES,
    ROW_KEY,
    FreshInputBindings,
    Ledger,
    RowProof,
    answer_signature,
    fresh_bindings_from_digests,
    input_ledger_signature,
    input_row_digest,
    inputs_path,
    load_ledger,
    record_bound_inputs,
    resolve_unbound_signatures,
    row_proof,
    unbound_inputs,
    verified_bound_proofs,
)
from base.lm.harness.antigravity.transcript.paths import cli_record_root, record_paths
from base.lm.harness.antigravity.transcript.text import legacy_marker_digest
from base.lm.harness.session import home_in
from base.lm.harness.session.transcript.record_file import RecordFile, RecordPrefix, scrub

PrefixReader = Callable[[str, Path | None, Event], RecordPrefix | None]

_SCAN_CHUNK_BYTES = 64 * 1024
_STREAM_CHUNK_BYTES = 256 * 1024
_LARGE_LINE_RESET_BYTES = 1024 * 1024

_GENERIC_KEYS = ("type", "status", "source", "step_index")
_USER_INPUT_KEYS = ("type", "status", "source", "step_index")
_PLANNER_KEYS = (
    "type",
    "status",
    "source",
    "step_index",
    "content",
    "thinking",
    "tool_calls",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
)
_SYSTEM_KEYS = ("type", "status", "source", "step_index")
_ERROR_KEYS = ("type", "status", "source", "step_index", "error")

_SUBAGENT_CREATE_PREFIX = "Created the following subagent:"
_MESSAGE_SENT_PREFIX = 'Message sent to "'
_BACKGROUND_TASK_PREFIX = "tool is running as a background task with task id:"


@dataclass(frozen=True, slots=True)
class _TailSentinel:
    offset: int
    end: int
    sha256: bytes


@dataclass(frozen=True, slots=True)
class _StreamMeta:
    file_id: tuple[int, int]
    end: int
    matches_prefix: bool


@dataclass(slots=True)
class _StreamResult:
    rows: list[dict[str, object]]
    offsets: list[int]
    tail: _TailSentinel | None
    user_entries: deque[tuple[int, tuple[str, int | None]]]
    proofs: dict[int, RowProof]
    meta: _StreamMeta


def projected_block_key(offsets: Sequence[int], evidence: Evidence | None) -> str | None:
    if evidence is None:
        return None
    row, field, ordinal = evidence
    return planner_block_key(offsets[row], field, ordinal)


async def read_startup_prefix(
    read: PrefixReader, session_id: str, home: Path | None
) -> RecordPrefix | None:
    started, cancelled = Event(), Event()

    def scan() -> RecordPrefix | None:
        started.set()
        return None if cancelled.is_set() else read(session_id, home, cancelled)

    async with asyncio.TaskGroup() as group:
        worker = group.create_task(asyncio.to_thread(scan))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            if not started.is_set():
                _ = worker.cancel()
            _ = await asyncio.gather(worker, return_exceptions=True)
            raise
        finally:
            cancelled.set()


def transcript_paths(conversation_id: str, *, home: Path) -> tuple[Path, Path]:
    return record_paths(cli_record_root(home), conversation_id)


def transcript_path(conversation_id: str, *, home: Path | None = None) -> Path | None:
    if home is None:
        return None
    return next(
        (path for path in transcript_paths(conversation_id, home=home) if path.is_file()), None
    )


def agy_home(home: Path | None, environ: Mapping[str, str] | None) -> Path:
    return home if home is not None else home_in(environ or {})


def _complete_end(handle: BufferedReader, size: int) -> int:
    position = size
    while position > 0:
        low = max(0, position - _SCAN_CHUNK_BYTES)
        _ = handle.seek(low)
        data = handle.read(position - low)
        cut = data.rfind(b"\n")
        if cut >= 0:
            return low + cut + 1
        position = low
    return 0


def _decode_row(line: bytes | bytearray) -> dict[str, object] | None:
    if not line.strip():
        return None
    try:
        text = line.decode("utf-8")
        raw = object_of(json.loads, text)
    except (UnicodeDecodeError, RecursionError, ValueError):
        return None
    if not is_object_dict(raw):
        return None
    _ = scrub(raw)
    return raw


def _iter_file_lines(
    handle: BufferedReader,
    start: int,
    end: int,
    prefix: RecordPrefix | None,
    prefix_state: list[tuple[bytes, int]],
) -> Iterator[tuple[int, int, bytes | bytearray]]:
    _ = handle.seek(start)
    pending = bytearray()
    chunk_base = start
    line_start = start
    prefix_hasher = hashlib.sha256() if prefix is not None and start == 0 else None
    prefix_fed = 0
    remaining = end - start
    while remaining > 0:
        chunk = handle.read(min(_STREAM_CHUNK_BYTES, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        if prefix_hasher is not None and prefix is not None and prefix_fed < prefix.end:
            take = min(len(chunk), prefix.end - prefix_fed)
            prefix_hasher.update(memoryview(chunk)[:take])
            prefix_fed += take
        cursor = 0
        while (newline := chunk.find(b"\n", cursor)) >= 0:
            piece = chunk[cursor : newline + 1]
            line_end = chunk_base + newline + 1
            if pending:
                pending.extend(piece)
                yield line_start, line_end, pending
                if len(pending) >= _LARGE_LINE_RESET_BYTES:
                    pending = bytearray()
                else:
                    pending.clear()
            else:
                yield line_start, line_end, piece
            cursor = newline + 1
            line_start = line_end
        if cursor < len(chunk):
            pending.extend(chunk[cursor:])
        chunk_base += len(chunk)
    prefix_state.append((prefix_hasher.digest() if prefix_hasher is not None else b"", prefix_fed))


def _generic_body_prefix(content: str) -> str:
    pos = 0
    while True:
        end = content.find("\n", pos)
        line = content[pos:] if end < 0 else content[pos:end]
        if not line.startswith(("Created At:", "Completed At:")) and line.strip():
            return line.lstrip()
        if end < 0:
            return ""
        pos = end + 1


def _keep_generic_content(row: dict[str, object]) -> bool:
    content = row.get("content")
    if not isinstance(content, str):
        return False
    status = row.get("status")
    source = row.get("source")
    if status == "RUNNING":
        return source == "MODEL" and PlannerRowCodec.launched_command(row) is not None
    head = _generic_body_prefix(content)
    if (
        status == "DONE"
        and source == "MODEL"
        and head.startswith((_SUBAGENT_CREATE_PREFIX, _MESSAGE_SENT_PREFIX))
    ):
        return True
    return head.lower().startswith(_BACKGROUND_TASK_PREFIX)


def _keep_system_content(row: dict[str, object]) -> bool:
    if row.get("status") not in ("DONE", None):
        return False
    content = row.get("content")
    if not isinstance(content, str):
        return False
    try:
        return classify_system_message(content) is not None
    except UnrecognisedError:
        return True


def _project_keys(row: dict[str, object], keys: tuple[str, ...]) -> dict[str, object]:
    return {key: row[key] for key in keys if key in row}


def _compact_generic(row: dict[str, object]) -> dict[str, object]:
    out = _project_keys(row, _GENERIC_KEYS)
    if _keep_generic_content(row):
        out["content"] = row["content"]
    return out


def _compact_user_input(row: dict[str, object]) -> dict[str, object]:
    out = _project_keys(row, _USER_INPUT_KEYS)
    media = row.get("media")
    if is_object_list(media) and media:
        out["media"] = [{} for _ in range(len(media))]
    content = row.get("content")
    if isinstance(content, str) and legacy_marker_digest(content) is not None:
        out["content"] = content
    return out


def _compact_system_message(row: dict[str, object]) -> dict[str, object]:
    out = _project_keys(row, _SYSTEM_KEYS)
    if _keep_system_content(row):
        out["content"] = row["content"]
    return out


def _compact_row(row: dict[str, object]) -> dict[str, object]:
    """Keep only fields read by TranscriptSnapshot consumers; strip any spoofed ROW_KEY."""
    row_type = row.get("type")
    if row_type == "GENERIC":
        return _compact_generic(row)
    if row_type == "USER_INPUT":
        return _compact_user_input(row)
    if row_type == "PLANNER_RESPONSE":
        return _project_keys(row, _PLANNER_KEYS)
    if row_type == "SYSTEM_MESSAGE":
        return _compact_system_message(row)
    if row_type == "ERROR_MESSAGE":
        return _project_keys(row, _ERROR_KEYS)
    if ROW_KEY in row:
        return {k: v for k, v in row.items() if k != ROW_KEY}
    return row


def _prune_user_entries(
    entries: deque[tuple[int, tuple[str, int | None]]], last_offset: int
) -> None:
    floor = last_offset - MAX_SCAN_BYTES
    while entries and entries[0][0] < floor:
        _ = entries.popleft()


def _stream_rows_after(
    path: Path,
    start: int,
    *,
    prefix: RecordPrefix | None = None,
    bound_offsets: Mapping[int, str] | None = None,
    unbound_digests: frozenset[str] = frozenset(),
) -> _StreamResult:
    rows: list[dict[str, object]] = []
    offsets: list[int] = []
    user_entries: deque[tuple[int, tuple[str, int | None]]] = deque()
    proofs: dict[int, RowProof] = {}
    tail: _TailSentinel | None = None

    prefix_state: list[tuple[bytes, int]] = []
    with path.open("rb") as handle:
        stat = fstat(handle.fileno())
        file_id = (stat.st_dev, stat.st_ino)
        end = max(start, _complete_end(handle, stat.st_size))
        for offset, line_end, line in _iter_file_lines(handle, start, end, prefix, prefix_state):
            raw = _decode_row(line)
            if raw is None:
                continue
            digest = hashlib.sha256(line).digest()
            tail = _TailSentinel(offset, line_end, digest)
            sig = answer_signature(raw)
            if sig is not None:
                user_entries.append((offset, sig))
            if (bound_offsets is not None and offset in bound_offsets) or (
                sig is not None and sig[0] in unbound_digests
            ):
                proofs[offset] = RowProof(input_row_digest(raw), sig)
            rows.append(_compact_row(raw))
            offsets.append(offset)
    prefix_digest, prefix_fed = prefix_state[0] if prefix_state else (b"", 0)

    if offsets:
        _prune_user_entries(user_entries, offsets[-1])
    matches_prefix = (
        prefix is not None
        and start == 0
        and prefix.end <= end
        and prefix_fed == prefix.end
        and prefix_digest == prefix.sha256
    )
    return _StreamResult(
        rows, offsets, tail, user_entries, proofs, _StreamMeta(file_id, end, matches_prefix)
    )


def _tail_matches(path: Path, sentinel: _TailSentinel) -> bool:
    try:
        with path.open("rb") as handle:
            stat = fstat(handle.fileno())
            if (
                sentinel.end > stat.st_size
                or sentinel.offset < 0
                or sentinel.end <= sentinel.offset
            ):
                return False
            if sentinel.offset > 0:
                _ = handle.seek(sentinel.offset - 1)
                if handle.read(1) != b"\n":
                    return False
            _ = handle.seek(sentinel.offset)
            hasher = hashlib.sha256()
            remaining = sentinel.end - sentinel.offset
            while remaining > 0:
                chunk = handle.read(min(_SCAN_CHUNK_BYTES, remaining))
                if not chunk:
                    return False
                hasher.update(chunk)
                remaining -= len(chunk)
            return hasher.digest() == sentinel.sha256
    except OSError:
        return False


def _read_row_at(path: Path, offset: int) -> dict[str, object] | None:
    if offset < 0:
        return None
    try:
        with path.open("rb") as handle:
            size = fstat(handle.fileno()).st_size
            if offset >= size:
                return None
            if offset > 0:
                _ = handle.seek(offset - 1)
                if handle.read(1) != b"\n":
                    return None
            _ = handle.seek(offset)
            buf = bytearray()
            while True:
                chunk = handle.read(_SCAN_CHUNK_BYTES)
                if not chunk:
                    return None
                newline = chunk.find(b"\n")
                if newline >= 0:
                    buf.extend(chunk[: newline + 1])
                    return _decode_row(buf)
                buf.extend(chunk)
    except OSError:
        return None


def _ensure_proof(path: Path, proofs: dict[int, RowProof], offset: int) -> RowProof | None:
    proof = proofs.get(offset)
    if proof is not None:
        return proof
    raw = _read_row_at(path, offset)
    if raw is None:
        return None
    proof = row_proof(raw)
    proofs[offset] = proof
    return proof


def _present_bound_proofs(
    path: Path,
    ledger: Ledger,
    offsets: Sequence[int],
    proofs: dict[int, RowProof],
) -> dict[int, RowProof]:
    present: dict[int, RowProof] = {}
    for offset in ledger.bound:
        if (
            _has_offset(offsets, offset)
            and (proof := _ensure_proof(path, proofs, offset)) is not None
        ):
            present[offset] = proof
    return present


def _merge_unbound_resolutions(
    resolved: dict[int, str],
    ledger: Ledger,
    offsets: Sequence[int],
    user_entries: Sequence[tuple[int, tuple[str, int | None]]],
    blocked: set[int],
) -> None:
    if not offsets:
        return
    floor = offsets[-1] - MAX_SCAN_BYTES
    unbound = [sent for sent in unbound_inputs(ledger) if sent.min_offset >= floor]
    if not unbound:
        return
    scan_sigs = [
        (offset, sig) for offset, sig in user_entries if offset >= floor and offset not in blocked
    ]
    scan_bound = {offset: key for offset, key in resolved.items() if offset >= floor}
    for offset, key in resolve_unbound_signatures(scan_sigs, scan_bound, unbound).items():
        if offset not in blocked:
            _ = resolved.setdefault(offset, key)


def _fresh_digests(
    path: Path,
    ledger: Ledger,
    resolved: Mapping[int, str],
    proofs: dict[int, RowProof],
) -> dict[int, str]:
    already_bound = {item.key for item in ledger.bound_entries()}
    digests: dict[int, str] = {}
    for offset, key in resolved.items():
        if key not in already_bound and (proof := _ensure_proof(path, proofs, offset)) is not None:
            digests[offset] = proof.row_digest
    return digests


def _resolve_from_index(
    path: Path,
    ledger_path: Path,
    ledger: Ledger,
    offsets: Sequence[int],
    user_entries: Sequence[tuple[int, tuple[str, int | None]]],
    proofs: dict[int, RowProof],
    *,
    has_unbound: bool,
) -> tuple[dict[int, str], FreshInputBindings | None]:
    present_bound = _present_bound_proofs(path, ledger, offsets, proofs)
    blocked: set[int] = set()
    resolved = verified_bound_proofs(present_bound, ledger, blocked=blocked)
    if has_unbound:
        _merge_unbound_resolutions(resolved, ledger, offsets, user_entries, blocked)
    digests = _fresh_digests(path, ledger, resolved, proofs)

    # Keep only proofs needed for currently bound or freshly resolved rows.
    keep = set(ledger.bound) | set(resolved)
    for stale in [offset for offset in proofs if offset not in keep]:
        del proofs[stale]

    return resolved, fresh_bindings_from_digests(ledger_path, resolved, digests, ledger)


def _has_offset(offsets: Sequence[int], offset: int) -> bool:
    idx = bisect_left(offsets, offset)
    return idx < len(offsets) and offsets[idx] == offset


def _apply_key_to_rows(
    rows: list[dict[str, object]], offsets: Sequence[int], resolved: Mapping[int, str]
) -> None:
    for offset, key in resolved.items():
        idx = bisect_left(offsets, offset)
        if idx < len(offsets) and offsets[idx] == offset:
            rows[idx] = {**rows[idx], ROW_KEY: key}


@dataclass(frozen=True, slots=True)
class TranscriptSnapshot:
    rows: list[dict[str, object]]
    offsets: tuple[int, ...]
    fresh: FreshInputBindings | None = None
    file_id: tuple[int, int] | None = None
    matches_prefix: bool = False

    def persist_bindings(self) -> None:
        if self.fresh is not None:
            record_bound_inputs(*self.fresh)

    @classmethod
    def for_session(cls, session_id: str | None, *, home: Path | None) -> TranscriptSnapshot:
        return cls.read(transcript_path(session_id, home=home) if session_id else None)

    @staticmethod
    def count_prefix(session_id: str, home: Path | None, cancelled: Event) -> RecordPrefix | None:
        if cancelled.is_set():
            return None
        path = transcript_path(session_id, home=home)
        try:
            return RecordFile(path).count_prefix(cancelled=cancelled) if path is not None else None
        except OSError:
            return None

    @classmethod
    def read(cls, path: Path | None, *, prefix: RecordPrefix | None = None) -> TranscriptSnapshot:
        if path is None:
            return cls([], ())
        ledger_path = inputs_path(path)
        try:
            ledger = load_ledger(ledger_path)
            unbound_digests = frozenset(item.text_sha256 for item in unbound_inputs(ledger))
            stream = _stream_rows_after(
                path,
                0,
                prefix=prefix,
                bound_offsets=ledger.bound,
                unbound_digests=unbound_digests,
            )
        except OSError:
            return cls([], ())
        has_unbound = bool(unbound_digests)
        resolved, fresh = _resolve_from_index(
            path,
            ledger_path,
            ledger,
            stream.offsets,
            stream.user_entries,
            stream.proofs,
            has_unbound=has_unbound,
        )
        _apply_key_to_rows(stream.rows, stream.offsets, resolved)
        return cls(
            stream.rows,
            tuple(stream.offsets),
            fresh,
            stream.meta.file_id,
            stream.meta.matches_prefix,
        )


class IncrementalTranscriptReader:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._file_id: tuple[int, int] | None = None
        self._read_end = 0
        self._watch_sig: tuple[int, ...] | None = None
        self._inputs_sig: tuple[int, ...] | None = None
        self._tail_sentinel: _TailSentinel | None = None
        self._rows: list[dict[str, object]] = []
        self._offsets: list[int] = []
        self._offsets_tuple: tuple[int, ...] | None = ()
        self._user_entries: deque[tuple[int, tuple[str, int | None]]] = deque()
        self._proofs: dict[int, RowProof] = {}
        self._applied_keys: dict[int, str] = {}
        self._has_unbound = False
        self._pending_fresh: FreshInputBindings | None = None

    def reset(self) -> None:
        with self._lock:
            self._clear()

    def _clear(self) -> None:
        self._path = None
        self._file_id = None
        self._read_end = 0
        self._watch_sig = None
        self._inputs_sig = None
        self._tail_sentinel = None
        self._rows = []
        self._offsets = []
        self._offsets_tuple = ()
        self._user_entries = deque()
        self._proofs = {}
        self._applied_keys = {}
        self._has_unbound = False
        self._pending_fresh = None

    def for_session(
        self,
        session_id: str | None,
        *,
        home: Path | None,
        prefix: RecordPrefix | None = None,
    ) -> TranscriptSnapshot:
        return self.read(
            transcript_path(session_id, home=home) if session_id else None, prefix=prefix
        )

    def read(self, path: Path | None, *, prefix: RecordPrefix | None = None) -> TranscriptSnapshot:
        with self._lock:
            if path is None:
                self._clear()
                return TranscriptSnapshot([], ())
            if prefix is not None:
                return TranscriptSnapshot.read(path, prefix=prefix)
            watch_sig = RecordFile(path).watch_signature()
            if watch_sig is None:
                self._clear()
                return TranscriptSnapshot([], ())
            file_id = (watch_sig[0], watch_sig[1])
            file_size = watch_sig[2]
            ledger_path = inputs_path(path)
            inputs_sig = input_ledger_signature(ledger_path)

            if (
                path == self._path
                and watch_sig == self._watch_sig
                and inputs_sig == self._inputs_sig
            ):
                return self._snapshot(self._pending_fresh)

            if path == self._path and file_id == self._file_id and file_size >= self._read_end:
                return self._read_incremental(path, watch_sig, ledger_path, inputs_sig)

            return self._read_full(path, watch_sig, ledger_path, inputs_sig)

    def _read_full(
        self,
        path: Path,
        watch_sig: tuple[int, ...],
        ledger_path: Path,
        inputs_sig: tuple[int, ...],
    ) -> TranscriptSnapshot:
        try:
            ledger = load_ledger(ledger_path)
            unbound = unbound_inputs(ledger)
            unbound_digests = frozenset(item.text_sha256 for item in unbound)
            stream = _stream_rows_after(
                path,
                0,
                bound_offsets=ledger.bound,
                unbound_digests=unbound_digests,
            )
        except OSError:
            self._clear()
            return TranscriptSnapshot([], ())
        has_unbound = bool(unbound)
        resolved, fresh = _resolve_from_index(
            path,
            ledger_path,
            ledger,
            stream.offsets,
            stream.user_entries,
            stream.proofs,
            has_unbound=has_unbound,
        )
        _apply_key_to_rows(stream.rows, stream.offsets, resolved)
        self._path = path
        self._file_id = stream.meta.file_id
        self._read_end = stream.meta.end
        self._watch_sig = watch_sig
        self._inputs_sig = inputs_sig
        self._tail_sentinel = stream.tail
        self._rows = stream.rows
        self._offsets = stream.offsets
        self._offsets_tuple = None
        self._user_entries = stream.user_entries
        self._proofs = stream.proofs
        self._applied_keys = dict(resolved)
        self._has_unbound = has_unbound
        self._pending_fresh = fresh
        return self._snapshot(fresh)

    def _read_incremental(
        self,
        path: Path,
        watch_sig: tuple[int, ...],
        ledger_path: Path,
        inputs_sig: tuple[int, ...],
    ) -> TranscriptSnapshot:
        needs_ledger = inputs_sig != self._inputs_sig or self._has_unbound
        ledger = load_ledger(ledger_path) if needs_ledger else None
        unbound_digests: frozenset[str] = (
            frozenset(item.text_sha256 for item in unbound_inputs(ledger))
            if ledger is not None
            else frozenset()
        )
        try:
            appended = self._append_tail(
                path,
                watch_sig,
                bound_offsets=ledger.bound if ledger is not None else None,
                unbound_digests=unbound_digests,
            )
        except OSError:
            self._clear()
            return TranscriptSnapshot([], ())
        if not appended:
            return self._read_full(path, watch_sig, ledger_path, inputs_sig)
        self._watch_sig = watch_sig
        if ledger is None:
            self._pending_fresh = None
            return self._snapshot(None)
        self._inputs_sig = inputs_sig
        self._has_unbound = bool(unbound_inputs(ledger))
        resolved, fresh = _resolve_from_index(
            path,
            ledger_path,
            ledger,
            self._offsets,
            self._user_entries,
            self._proofs,
            has_unbound=self._has_unbound,
        )
        self._apply_bindings(resolved)
        self._pending_fresh = fresh
        return self._snapshot(fresh)

    def _snapshot(self, fresh: FreshInputBindings | None) -> TranscriptSnapshot:
        if self._offsets_tuple is None:
            self._offsets_tuple = tuple(self._offsets)
        return TranscriptSnapshot(
            list(self._rows), self._offsets_tuple, fresh, self._file_id, matches_prefix=False
        )

    def _append_tail(
        self,
        path: Path,
        watch_sig: tuple[int, ...],
        *,
        bound_offsets: Mapping[int, str] | None,
        unbound_digests: frozenset[str],
    ) -> bool:
        if watch_sig == self._watch_sig:
            return True
        if self._tail_sentinel is not None and not _tail_matches(path, self._tail_sentinel):
            return False
        stream = _stream_rows_after(
            path,
            self._read_end,
            bound_offsets=bound_offsets,
            unbound_digests=unbound_digests,
        )
        if stream.meta.file_id != self._file_id:
            return False
        self._read_end = stream.meta.end
        if not stream.rows:
            return True
        self._rows.extend(stream.rows)
        self._offsets.extend(stream.offsets)
        self._offsets_tuple = None
        self._tail_sentinel = stream.tail
        self._user_entries.extend(stream.user_entries)
        _prune_user_entries(self._user_entries, self._offsets[-1])
        self._proofs.update(stream.proofs)
        return True

    def _apply_bindings(self, resolved: Mapping[int, str]) -> None:
        for offset in set(self._applied_keys) | set(resolved):
            idx = bisect_left(self._offsets, offset)
            if idx >= len(self._offsets) or self._offsets[idx] != offset:
                continue
            new_key = resolved.get(offset)
            if self._applied_keys.get(offset) == new_key:
                continue
            row = self._rows[idx]
            if new_key is not None:
                self._rows[idx] = {**row, ROW_KEY: new_key}
                self._applied_keys[offset] = new_key
            else:
                self._rows[idx] = {k: v for k, v in row.items() if k != ROW_KEY}
                _ = self._applied_keys.pop(offset, None)
