from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.harness.antigravity.transcript import window as antigravity
from meiva_meta_harness.harness.antigravity.transcript.file import AntigravityRecordFile
from meiva_meta_harness.harness.claude.transcript import window as claude
from meiva_meta_harness.harness.codex.transcript import window as codex
from meiva_meta_harness.harness.codex.transcript.window import codex_home
from meiva_meta_harness.harness.session.transcript.entries import AnyEntry, InputRow
from meiva_meta_harness.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    FileRow,
    RecordFile,
    UnreadRows,
)

# meiva:note
# What differs between the CLIs whose timeline is read from their own record, chosen by the harness: where the record
# file is, how the id we sent an input with is spelled in it, which rows are inputs, how a run of rows is read into
# entries, and the key a reply is delivered under. Everything after that (the window read, the projection, the inbound
# mapping, the live sink, the operation, the gateway) is one piece of code for all of them. The dispatch here is the
# one owner of record-read eligibility: a harness without a CLI record is refused.
# meiva:link meiva_meta_harness/harness/docs/transcript-projection.md


class EntryReader(Protocol):
    pending_calls: bool

    def entries(self, rows: Sequence[FileRow]) -> tuple[AnyEntry, ...]: ...


def entry_reader(
    harness: str,
    unread: UnreadRows,
    *,
    file: RecordFile | None = None,
    start: int = 0,
) -> EntryReader:
    match Harness(harness):
        case Harness.CLAUDE_CODE:
            return claude.EntryParser(unread)
        case Harness.CODEX:
            prefix = (
                file.rows_before(start, MAX_BLOCK_BYTES).rows
                if file is not None and start > 0
                else ()
            )
            return codex.EntryParser(unread, spawn_prefix=prefix)
        case Harness.ANTIGRAVITY:
            return antigravity.EntryParser(unread)
        case other:
            raise ValueError(f"the timeline of harness {other.value!r} is not read from its record")


def wire_id(harness: str, key: str) -> str:
    match Harness(harness):
        case Harness.CLAUDE_CODE:
            return claude.wire_id(key)
        case Harness.CODEX:
            return codex.wire_id(key)
        case Harness.ANTIGRAVITY:
            return antigravity.wire_id(key)
        case other:
            raise ValueError(f"the timeline of harness {other.value!r} is not read from its record")


def input_wire_ids(harness: str, rows: Sequence[FileRow]) -> dict[str, InputRow]:
    match Harness(harness):
        case Harness.CLAUDE_CODE:
            return claude.input_wire_ids(rows)
        case Harness.CODEX:
            return codex.input_wire_ids(rows)
        case Harness.ANTIGRAVITY:
            return antigravity.input_wire_ids(rows)
        case other:
            raise ValueError(f"the timeline of harness {other.value!r} is not read from its record")


# meiva:note
# The record file of a session as the session itself finds it, or None when it is not there (a thread that has run no
# turn has no file yet). `workspace` is the session's working directory, which Claude files its record under and Codex
# does not need.
def session_file(
    harness: str,
    environ: Mapping[str, str],
    workspace: Path,
    session_id: str,
    *,
    agy_record_root: Path | None = None,
) -> Path | None:
    match Harness(harness):
        case Harness.CLAUDE_CODE:
            return claude.session_file(environ, workspace, session_id)
        case Harness.CODEX:
            return codex.session_file(codex_home(environ), session_id)
        case Harness.ANTIGRAVITY:
            return antigravity.session_file(_agy_root(agy_record_root), session_id)
        case other:
            raise ValueError(f"the timeline of harness {other.value!r} is not read from its record")


# meiva:note
# Where the file was looked for, for a message.
def record_location(
    harness: str,
    environ: Mapping[str, str],
    workspace: Path,
    *,
    agy_record_root: Path | None = None,
) -> str:
    match Harness(harness):
        case Harness.CLAUDE_CODE:
            return claude.record_location(environ, workspace)
        case Harness.CODEX:
            return codex.record_location(codex_home(environ))
        case Harness.ANTIGRAVITY:
            return str(_agy_root(agy_record_root))
        case other:
            raise ValueError(f"the timeline of harness {other.value!r} is not read from its record")


def _agy_root(root: Path | None) -> Path:
    if root is None:
        raise ValueError("Antigravity record lookup requires a record root")
    return root


# meiva:note
# The compressed form of a session's record, when the CLI keeps one (Codex) and the plain file is not there.
def compressed_file(harness: str, environ: Mapping[str, str], session_id: str) -> Path | None:
    match Harness(harness):
        case Harness.CODEX:
            return codex.compressed_file(codex_home(environ), session_id)
        case _:
            return None


# meiva:note
# The name of a file of the session that was found but is not of a form this reader reads (None when there is none: Claude's
# record has only the one form). A file that is there and unreadable is told from one that is not there. `packed_is_readable`
# says whether the compressed form counts as readable (the cold read reads it; the live path does not).
def unreadable_file(
    harness: str, environ: Mapping[str, str], session_id: str, *, packed_is_readable: bool
) -> str | None:
    match Harness(harness):
        case Harness.CODEX:
            return codex.unreadable_file(
                codex_home(environ), session_id, packed_is_readable=packed_is_readable
            )
        case _:
            return None


# meiva:note
# A reply's publication key: the CLI's own id of the row that holds it, under a prefix per harness, so it is the same
# however often and from wherever the row is read and cannot meet a key of another scheme. `entry_key` is the key of the
# entry the reply was projected from.
REPLY_KEY_PREFIX = {
    Harness.CLAUDE_CODE: "harness:claude:",
    Harness.CODEX: "harness:codex:",
    Harness.ANTIGRAVITY: "harness:antigravity:",
}


def reply_key_prefix(harness: str) -> str:
    return REPLY_KEY_PREFIX[Harness(harness)]


def reply_key(harness: str, entry_key: str, conversation_id: str | None = None) -> str:
    match Harness(harness):
        case Harness.CLAUDE_CODE:
            return f"{reply_key_prefix(harness)}{entry_key.removeprefix('claude:')}"
        case Harness.CODEX:
            return f"{reply_key_prefix(harness)}{entry_key.removeprefix('agent:')}"
        case Harness.ANTIGRAVITY:
            if conversation_id is None:
                raise ValueError("Antigravity publication requires a conversation id")
            return f"{reply_key_prefix(harness)}{conversation_id}:{entry_key.removeprefix('agy:')}"
        case other:
            raise ValueError(f"the timeline of harness {other.value!r} is not read from its record")


def record_file(harness: str, path: Path) -> RecordFile:
    return (
        AntigravityRecordFile(path) if Harness(harness) is Harness.ANTIGRAVITY else RecordFile(path)
    )
