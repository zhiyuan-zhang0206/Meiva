from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.codex.transcript.rollout import RolloutReader, parse_rollout_line
from base.lm.harness.session import home_in
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    Anomaly,
    AnyEntry,
    InputRow,
)
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows, stamp_of

# meiva:note
# The Codex half of reading a thread's timeline at the moment it is asked for: where the rollout file lives, which
# rows of it hold a person's input and what its rows mean; the reading of bytes is shared (`session/transcript/
# record_file.py`) and what a timeline shows is the shared projection. The file is the one the thread itself writes
# (`$HOME/.codex/sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl`), read from disk and not through the app-server connection: the cold read runs in another
# process than the agent host and has no connection, and a file has no lifecycle that can be mistaken for "nothing
# there". A rollout only grows (a resume appends to the same file, a compaction appends, a fork starts a new file with
# only its own rows), so a row's byte offset is its identity, and it replaces the rollout's own `ordinal` as the `seq`
# of the entries read from it. A thread that has run no turn has no file yet. The input key we send is the
# `clientUserMessageId`, so the wire id of an input is its key.
# meiva:link base/lm/harness/codex/docs/codex.md

CLI = "Codex"


def wire_id(key: str) -> str:
    return key


def codex_home(environ: Mapping[str, str]) -> Path:
    return home_in(environ) / ".codex"


def rollout_path(codex_home: Path, thread_id: str) -> Path | None:
    matches = sorted((codex_home / "sessions").glob(f"*/*/*/rollout-*{thread_id}.jsonl"))
    return matches[-1] if matches else None


def record_location(home: Path) -> str:
    return str(home / "sessions")


def session_file(home: Path, thread_id: str) -> Path | None:
    return rollout_path(home, thread_id)


# meiva:note
# The thread's rollout in the form the CLI compresses it to once it is cold (`<name>.jsonl.zst`), when the plain file is not
# there: the CLI restores the plain file under its own name when it resumes the thread, so this form is only ever read as a
# whole window, never followed.
def compressed_file(home: Path, thread_id: str) -> Path | None:
    found = sorted((home / "sessions").glob(f"*/*/*/rollout-*{thread_id}.jsonl.zst"))
    return found[-1] if found else None


# meiva:note
# The rollout of a thread its user archived: the CLI moves the file here, plain or compressed, and out again when the
# thread is unarchived.
def archived_file(home: Path, thread_id: str) -> Path | None:
    found = sorted((home / "archived_sessions").rglob(f"rollout-*{thread_id}.jsonl*"))
    return found[-1] if found else None


def unique_resume_rollout(home: Path, session_id: str, *, allow_compressed: bool) -> Path:
    live, archived = home / "sessions", home / "archived_sessions"
    filename = f"rollout-*-{session_id}.jsonl"
    patterns = (filename, f"{filename}.zst")
    candidates = tuple(path for pattern in patterns for path in live.glob(f"*/*/*/{pattern}"))
    if len(candidates) != 1 or any(
        path for pattern in patterns for path in archived.rglob(pattern)
    ):
        raise ValueError("Codex resume requires one unambiguous rollout under sessions")
    path = candidates[0]
    if (path.name.endswith(".zst") and not allow_compressed) or path.resolve(strict=True) != path:
        raise ValueError("Codex resume rollout is not at its expected local path")
    return path


# meiva:note
# A file the thread has under its home that this reader does not read (neither the plain nor the compressed form): its
# name, so that "found but unreadable" is told from "not there". With `packed_is_readable` false the compressed form
# counts too, for the live path, which never reads it.
def unreadable_file(home: Path, thread_id: str, *, packed_is_readable: bool) -> str | None:
    found = sorted(
        path.name
        for path in (home / "sessions").glob(f"*/*/*/rollout-*{thread_id}*")
        if not path.name.endswith(".jsonl")
        and not (packed_is_readable and path.name.endswith(".jsonl.zst"))
    )
    return found[-1] if found else None


# meiva:note
# Rows become entries named by byte offset. The same reader remembers turns and spawn links
# across batches and when parsing the whole file.
class EntryParser:
    pending_calls = True

    def __init__(self, unread: UnreadRows, *, spawn_prefix: Sequence[FileRow] = ()) -> None:
        self._reader = RolloutReader(MAIN_RECORD)
        self._reader.seed_spawns({**row.row, "ordinal": row.offset} for row in spawn_prefix)
        self._unread = unread

    def entries(self, rows: Sequence[FileRow]) -> tuple[AnyEntry, ...]:
        found: list[AnyEntry] = []
        for entry in self._reader.entries({**row.row, "ordinal": row.offset} for row in rows):
            if isinstance(entry, Anomaly):
                self._unread.report(CLI, entry)
            else:
                found.append(entry)
        return tuple(found)


# meiva:note
# The ids Codex kept for the person's inputs among the rows, each with the time its row was written: the ids to match
# to inbox rows. Only a user message that carries our `clientUserMessageId` can be one of ours.
def input_wire_ids(rows: Sequence[FileRow]) -> dict[str, InputRow]:
    wanted: dict[str, InputRow] = {}
    for row in rows:
        wire = _client_id(row.row)
        stamp = stamp_of(row.row.get("timestamp"))
        if wire is not None and stamp is not None:
            wanted[wire] = InputRow(stamp)
    return wanted


def _client_id(row: Mapping[str, object]) -> str | None:
    payload = row.get("payload")
    if row.get("type") != "event_msg" or not is_object_dict(payload):
        return None
    item = payload.get("item")
    if payload.get("type") != "item_completed" or not is_object_dict(item):
        return None
    wire = item.get("client_id")
    return wire if item.get("type") == "UserMessage" and isinstance(wire, str) else None


def standing_context_entries(row: FileRow) -> list[AnyEntry]:
    return parse_rollout_line({**row.row, "ordinal": row.offset}, record=MAIN_RECORD)
