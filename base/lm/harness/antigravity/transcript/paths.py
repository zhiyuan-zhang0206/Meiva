from __future__ import annotations

from pathlib import Path


def cli_record_root(home: Path) -> Path:
    return home / ".gemini" / "antigravity-cli" / "brain"


def app_record_root(home: Path) -> Path:
    return home / ".gemini" / "antigravity" / "brain"


def record_paths(record_root: Path, session_id: str) -> tuple[Path, Path]:
    logs = record_root / session_id / ".system_generated" / "logs"
    return logs / "transcript_full.jsonl", logs / "transcript.jsonl"
