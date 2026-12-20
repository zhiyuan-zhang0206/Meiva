"""Read standing-context delivery from the provider's append-only session record."""

from collections.abc import Callable
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.lm.system_note import has_standing_context
from meiva_meta_harness.harness.antigravity.transcript.snapshot import transcript_paths
from meiva_meta_harness.harness.antigravity.transcript.window import standing_context_entry
from meiva_meta_harness.harness.claude.transcript.parse import ParseState, parse_row
from meiva_meta_harness.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.harness.codex.transcript.window import (
    session_file,
    standing_context_entries,
)
from meiva_meta_harness.harness.session.transcript.entries import Compaction, HumanInput
from meiva_meta_harness.harness.session.transcript.record_file import FileRow, RecordFile

type _Marker = tuple[int, bool]  # Record position, whether standing context is due.
type _Classify = Callable[[FileRow], _Marker | None]


class WindowRecord:
    def __init__(
        self,
        watch_signature: Callable[
            [RecordFile], tuple[int, ...] | None
        ] = RecordFile.watch_signature,
    ) -> None:
        self._watch_signature = watch_signature
        self._files: dict[Path, tuple[tuple[int, ...], int, _Marker | None]] = {}

    def claude_pending(self, home: Path, workspace: Path, session: str) -> int | None:
        marker = self._latest(project_record_path(home, workspace, session), _claude_marker)
        return marker[0] if marker is not None and marker[1] else None

    def codex_pending(self, home: Path, session: str) -> int | None:
        path = session_file(home, session)
        marker = self._latest(path, _codex_marker) if path is not None else None
        return marker[0] if marker is not None and marker[1] else None

    def agy_pending(self, home: Path, session: str) -> int | None:
        # Full and lite views can become available in either order. Compare their
        # latest relevant rows in the conversation's shared step numbering.
        markers = (self._latest(path, _agy_marker) for path in transcript_paths(session, home=home))
        latest = max(
            (marker for marker in markers if marker is not None),
            key=lambda marker: (marker[0], not marker[1]),
            default=None,
        )
        return latest[0] if latest is not None and latest[1] else None

    def _latest(self, path: Path, classify: _Classify) -> _Marker | None:
        record = RecordFile(path)
        cached = self._files.get(path)
        signature = self._watch_signature(record)
        if signature is None or (cached is not None and cached[0] == signature):
            return cached[2] if cached is not None else None
        floor, previous = 0, None
        if cached is not None and signature[:2] == cached[0][:2] and signature[2] > cached[0][2]:
            _, floor, previous = cached
        try:
            end = record.complete_end()
            latest = _scan(record, classify, end=end, floor=floor) or previous
        except FileNotFoundError:
            # A transcript view can disappear between stat and any of the reads.
            return cached[2] if cached is not None else None
        self._files[path] = signature, end, latest
        return latest


def _scan(record: RecordFile, classify: _Classify, *, end: int, floor: int) -> _Marker | None:
    while end > floor:
        block = record.rows_before(end)
        for row in reversed(block.rows):
            if row.offset < floor:
                break
            marker = classify(row)
            if marker is not None:
                return marker
        if block.start >= end:
            break
        end = block.start
    return None


def _note(entry: object) -> bool | None:
    if isinstance(entry, Compaction):
        return True
    if isinstance(entry, HumanInput) and has_standing_context(entry.text):
        return False
    return None


def _claude_marker(row: FileRow) -> _Marker | None:
    if row.row.get("type") not in ("system", "user", "attachment"):
        return None
    _, entries = parse_row(ParseState(), row.row, line=row.offset)
    return next(((row.offset, due) for entry in entries if (due := _note(entry)) is not None), None)


def _codex_marker(row: FileRow) -> _Marker | None:
    kind, payload = row.row.get("type"), row.row.get("payload")
    if kind == "compacted":
        return row.offset, True
    if (
        kind != "event_msg"
        or not is_object_dict(payload)
        or payload.get("type") != "item_completed"
    ):
        return None
    item = payload.get("item")
    if not is_object_dict(item) or item.get("type") not in ("ContextCompaction", "UserMessage"):
        return None
    entries = standing_context_entries(row)
    return next(((row.offset, due) for entry in entries if (due := _note(entry)) is not None), None)


def _agy_marker(row: FileRow) -> _Marker | None:
    found = standing_context_entry(row)
    if found is None:
        return None
    step, entry = found
    due = _note(entry)
    return (step, due) if due is not None else None
