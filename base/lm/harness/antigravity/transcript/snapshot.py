from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from base.host.boundary.jsonl import read_jsonl_rows
from base.host.env.harness_binaries import resolve_user_home
from base.lm.harness.antigravity.transcript.input_store import bind_inputs
from base.lm.harness.session.transcript.record_file import RecordFile


def transcript_path(conversation_id: str, *, home: Path | None = None) -> Path | None:
    log_dir = (
        resolve_user_home(home)
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
    )
    for filename in ("transcript_full.jsonl", "transcript.jsonl"):
        path = log_dir / filename
        if path.is_file():
            return path
    return None


def transcript_rows(conversation_id: str, *, home: Path | None = None) -> list[dict[str, object]]:
    path = transcript_path(conversation_id, home=home)
    if path is None:
        return []
    try:
        return read_jsonl_rows(path)
    except (OSError, ValueError):
        return []


@dataclass(frozen=True, slots=True)
class TranscriptSnapshot:
    rows: list[dict[str, object]]
    offsets: tuple[int, ...]
    fresh: tuple[Path, Mapping[int, str]] | None = None

    @classmethod
    def for_session(cls, session_id: str | None, *, home: Path | None) -> TranscriptSnapshot:
        return cls.read(transcript_path(session_id, home=home) if session_id else None)

    @staticmethod
    def row_count(session_id: str, *, home: Path | None) -> int:
        path = transcript_path(session_id, home=home)
        try:
            return RecordFile(path).row_count() if path is not None else 0
        except OSError:
            return 0

    @classmethod
    def read(cls, path: Path | None) -> TranscriptSnapshot:
        if path is None:
            return cls([], ())
        try:
            records = RecordFile(path).rows_after(0).rows
        except OSError:
            return cls([], ())
        rows, fresh = bind_inputs(path, records)
        return cls(rows, tuple(record.offset for record in records), fresh)
