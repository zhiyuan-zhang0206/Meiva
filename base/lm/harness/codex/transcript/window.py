from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from base.lm.harness.codex.transcript.rollout import RolloutReader, parse_rollout_line
from base.lm.harness.session import home_in
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    Anomaly,
    AnyEntry,
)
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows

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


# meiva:note
# Rows become entries named by byte offset. The same reader remembers turns and spawn links
# across batches and when parsing the whole file.
class EntryParser:
    def __init__(self, unread: UnreadRows) -> None:
        self._reader = RolloutReader(MAIN_RECORD)
        self._unread = unread

    def entries(self, rows: Sequence[FileRow]) -> tuple[AnyEntry, ...]:
        found: list[AnyEntry] = []
        for entry in self._reader.entries({**row.row, "ordinal": row.offset} for row in rows):
            if isinstance(entry, Anomaly):
                self._unread.report(CLI, entry)
            else:
                found.append(entry)
        return tuple(found)


def standing_context_entries(row: FileRow) -> list[AnyEntry]:
    return parse_rollout_line({**row.row, "ordinal": row.offset}, record=MAIN_RECORD)
