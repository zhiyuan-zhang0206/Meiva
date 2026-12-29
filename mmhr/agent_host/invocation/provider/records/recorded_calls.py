"""Read every model call an external CLI wrote to its session record, sub-agents included.

A call is one row (Claude Code: one message id) with its own token counts, whatever became of the
turn around it. A record file grows at its end, so a `CallReader` reads what a file gained since the
last confirmed read, and the whole file when it was changed in another way.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from io import BufferedReader
from itertools import islice
from os import fstat, stat_result
from pathlib import Path
from typing import BinaryIO

import zstandard

from base.api_contracts.runtime.agent.runtime_locators import RecordHarness
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.subagents import parse_child
from base.lm.harness.antigravity.transcript import (
    app_record_root,
    cli_record_root,
    record_paths,
)
from base.lm.harness.codex.transcript.window import (
    archived_file,
    compressed_file,
    session_file,
)
from base.lm.harness.session.transcript.record_file import stamp_of
from base.lm.pricing import Unpriced
from base.lm.usage.reading import ReportedCounts, UsageReading, added, read_usage
from base.log import logger

from .record_reading import ReadMark

type Row = Mapping[str, object]


@dataclass(frozen=True, slots=True)
class RecordedCall:
    """One model call as its CLI recorded it."""

    harness: RecordHarness
    call_id: str
    occurred_at: datetime | None
    model: str | None
    usage: UsageReading | Unpriced

    @property
    def tokens_out(self) -> int:
        return 0 if isinstance(self.usage, Unpriced) else self.usage.tokens_out

    def supersedes(self, other: RecordedCall) -> bool:
        """Claude Code repeats a message's usage on each of its rows, and an early row can hold the
        count from before the reply was written. A row that could be read beats one that could not."""
        if isinstance(self.usage, Unpriced):
            return isinstance(other.usage, Unpriced)
        return isinstance(other.usage, Unpriced) or self.tokens_out >= other.tokens_out


@dataclass(frozen=True, slots=True)
class RecordHome:
    harness: RecordHarness
    provider_home: Path


@dataclass(frozen=True, slots=True)
class _Cursor:
    # Of a packed file only its state is kept: it is read whole.
    mark: ReadMark
    model: str | None = None


@dataclass(slots=True)
class _File:
    """The unread part of one record file, folded into calls."""

    session_id: str
    model: str | None
    calls: dict[str, RecordedCall] = field(default_factory=dict)
    children: set[str] = field(default_factory=set)

    def add(self, call: RecordedCall) -> None:
        known = self.calls.get(call.call_id)
        if known is None or call.supersedes(known):
            self.calls[call.call_id] = call


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _claude_row(file: _File, row: Row, offset: int) -> None:
    message = row.get("message")
    if (
        row.get("type") != "assistant"
        or row.get("sessionId") != file.session_id
        or row.get("isApiErrorMessage") is True
        # A forked session starts with the rows of the session it came from.
        or "forkedFrom" in row
        or not is_object_dict(message)
        or message.get("model") == "<synthetic>"
        or not is_object_dict(usage := message.get("usage"))
    ):
        return
    detail = usage.get("cache_creation")
    split = detail if is_object_dict(detail) else {}
    write_5m = split.get("ephemeral_5m_input_tokens")
    write_1h = split.get("ephemeral_1h_input_tokens")
    written = usage.get("cache_creation_input_tokens")
    cache_read = usage.get("cache_read_input_tokens")
    reply = usage.get("output_tokens_details")
    file.add(
        RecordedCall(
            harness="claude_code",
            call_id=f"claude:{file.session_id}:{_text(message.get('id')) or f'offset:{offset}'}",
            occurred_at=stamp_of(row.get("timestamp")),
            model=_text(message.get("model")),
            usage=read_usage(
                usage,
                ReportedCounts(
                    tokens_in=added(
                        usage.get("input_tokens"),
                        cache_read,
                        added(0, write_5m, write_1h) if written is None else written,
                    ),
                    tokens_out=usage.get("output_tokens"),
                    tokens_reasoning=reply.get("thinking_tokens")
                    if is_object_dict(reply)
                    else None,
                    cache_read=cache_read,
                    cache_write_5m=write_5m,
                    cache_write_1h=write_1h,
                    cache_write=written,
                ),
            ),
        )
    )


def _codex_row(file: _File, row: Row, offset: int) -> None:
    payload = row.get("payload")
    if not is_object_dict(payload):
        return
    match row.get("type"):
        case "turn_context":
            file.model = _text(payload.get("model")) or file.model
        case "event_msg":
            item = payload.get("item")
            if is_object_dict(item) and item.get("type") == "SubAgentActivity":
                child = _text(item.get("agent_thread_id"))
                if child is not None and child != file.session_id:
                    file.children.add(child)
        case "token_usage_record":
            usage = payload.get("usage")
            if not is_object_dict(usage):
                return
            response = _text(payload.get("response_id")) or f"offset:{offset}"
            file.add(
                RecordedCall(
                    harness="codex",
                    call_id=f"codex:{file.session_id}:{response}",
                    occurred_at=stamp_of(row.get("timestamp")),
                    model=_text(payload.get("model")) or file.model,
                    usage=read_usage(
                        usage,
                        ReportedCounts(
                            tokens_in=usage.get("input_tokens"),
                            tokens_out=usage.get("output_tokens"),
                            tokens_reasoning=usage.get("reasoning_output_tokens"),
                            cache_read=usage.get("cached_input_tokens"),
                            cache_write=usage.get("cache_write_input_tokens"),
                        ),
                    ),
                )
            )
        case _:
            return


def _agy_row(file: _File, row: Row, offset: int) -> None:
    kind = row.get("type")
    # A CHECKPOINT row is the call that summarized the conversation.
    if kind != "PLANNER_RESPONSE" and not (kind == "CHECKPOINT" and "input_tokens" in row):
        return
    file.model = _text(row.get("model")) or file.model
    cache_read = row.get("cache_read_tokens")
    report = {key: value for key, value in row.items() if key.endswith("_tokens")}
    file.add(
        RecordedCall(
            harness="antigravity",
            call_id=f"agy:{file.session_id}:{offset}",
            occurred_at=stamp_of(row.get("created_at")),
            model=file.model,
            usage=read_usage(
                report,
                ReportedCounts(
                    tokens_in=added(row.get("input_tokens"), cache_read),
                    tokens_out=row.get("output_tokens"),
                    tokens_reasoning=row.get("thinking_tokens"),
                    cache_read=cache_read,
                ),
            ),
        )
    )


type _RowReader = Callable[[_File, Row, int], None]

# The rows each reader can use, told apart before the JSON is decoded.
_READERS: Mapping[RecordHarness, tuple[_RowReader, tuple[bytes, ...]]] = {
    "claude_code": (_claude_row, (b'"usage"',)),
    "codex": (_codex_row, (b"token_usage_record", b"turn_context", b"SubAgentActivity")),
    "antigravity": (_agy_row, (b"PLANNER_RESPONSE", b"CHECKPOINT")),
}


@contextmanager
def _opened(path: Path) -> Generator[tuple[BinaryIO, stat_result]]:
    with path.open("rb") as raw:
        info = fstat(raw.fileno())
        if path.suffix != ".zst":
            yield raw, info
            return
        with zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True) as stream:
            yield BufferedReader(stream), info


def _fits(mark: ReadMark, stream: BinaryIO, info: stat_result, *, packed: bool) -> bool:
    if packed:
        return mark.may_hold(info)
    return mark.tail_if_unchanged(stream, info) is not None


def _claude_files(home: RecordHome, session_id: str) -> Iterator[Path]:
    # Resumed in another folder, a session goes on in a file there. Some of them start as a copy.
    for main in sorted((home.provider_home / "projects").glob(f"*/{session_id}.jsonl")):
        yield main
        # Sub-agent rows carry the parent's session id.
        yield from sorted((main.with_suffix("") / "subagents").rglob("agent-*.jsonl"))


def _codex_files(home: RecordHome, session_id: str) -> Iterator[Path]:
    finders = (session_file, compressed_file, archived_file)
    paths = (find(home.provider_home, session_id) for find in finders)
    yield from islice(filter(None, paths), 1)


def _agy_files(home: RecordHome, session_id: str) -> Iterator[Path]:
    roots = (cli_record_root(home.provider_home), app_record_root(home.provider_home))
    paths = (path for root in roots for path in record_paths(root, session_id))
    yield from islice(filter(Path.is_file, paths), 1)


def _agy_children(transcript: Path) -> Iterator[str]:
    for path in sorted((transcript.parent.parent / "subagents").glob("*.json")):
        try:
            child = parse_child(object_of(json.loads, path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
        if child is not None:
            yield child.conversation_id


_FILES: Mapping[RecordHarness, Callable[[RecordHome, str], Iterator[Path]]] = {
    "claude_code": _claude_files,
    "codex": _codex_files,
    "antigravity": _agy_files,
}


@dataclass(frozen=True, slots=True)
class UnreadCalls:
    calls: tuple[RecordedCall, ...]
    cursors: Mapping[Path, _Cursor]


@dataclass(slots=True)
class CallReader:
    _cursors: dict[Path, _Cursor] = field(default_factory=dict)
    _children: dict[str, set[str]] = field(default_factory=dict)

    def unread(self, home: RecordHome, session_id: str) -> UnreadCalls:
        """The calls a session and its sub-agents recorded since the last `confirm`."""
        calls: dict[str, RecordedCall] = {}
        cursors: dict[Path, _Cursor] = {}
        pending, seen = [session_id], {session_id}
        while pending:
            thread = pending.pop()
            children = self._children.setdefault(thread, set())
            for path in _FILES[home.harness](home, thread):
                try:
                    found = self._read(home.harness, thread, path, cursors)
                except (OSError, zstandard.ZstdError) as error:
                    logger.warning("Model calls in {} are unreadable: {}", path, error)
                    continue
                for call in found.calls.values():
                    known = calls.get(call.call_id)
                    if known is None or not known.supersedes(call):
                        calls[call.call_id] = call
                children |= found.children
                if home.harness == "antigravity":
                    children.update(_agy_children(path))
            pending.extend(sorted(children - seen))
            seen |= children
        return UnreadCalls(tuple(calls.values()), cursors)

    def confirm(self, unread: UnreadCalls) -> None:
        """Do not read these calls again: the ledger has them."""
        self._cursors.update(unread.cursors)

    def _read(
        self, harness: RecordHarness, session_id: str, path: Path, cursors: dict[Path, _Cursor]
    ) -> _File:
        read_row, marks = _READERS[harness]
        saved = self._cursors.get(path)
        with _opened(path) as (stream, info):
            packed = path.suffix == ".zst"
            if saved is not None and not _fits(saved.mark, stream, info, packed=packed):
                saved = None
            if saved is not None and info.st_size == saved.mark.info.st_size:
                return _File(session_id, saved.model)
            file, offset = _File(session_id, None), 0
            if not packed:
                if saved is not None:
                    file.model, offset = saved.model, saved.mark.end
                _ = stream.seek(offset)
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                if any(mark in line for mark in marks):
                    try:
                        row = object_of(json.loads, line)
                    except ValueError:
                        row = None
                    if is_object_dict(row):
                        read_row(file, row, offset)
                offset += len(line)
            tail = b"" if packed else ReadMark.tail_before(stream, offset)
            cursors[path] = _Cursor(ReadMark.of(info, offset, tail), file.model)
        return file
