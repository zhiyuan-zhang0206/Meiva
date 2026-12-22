"""The model settings a Codex thread's rollout JSONL recorded last."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.codex.desktop import validated_reasoning_effort
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    Block,
    FileRow,
    RecordFile,
    RecordReadBudgetError,
)

_log = logging.getLogger(__name__)


def _nonempty_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _read_block(path: Path, offset: int, bound: int) -> Block:
    record = RecordFile(path)
    width = min(BLOCK_BYTES, bound - offset)
    block = record.rows_forward(offset, width)
    if block.end == offset and bound > offset + width:
        block = record.rows_forward(offset, min(MAX_BLOCK_BYTES, bound - offset))
    if block.end == offset and bound - offset >= MAX_BLOCK_BYTES:
        raise RecordReadBudgetError("A Codex rollout row exceeds the read limit")
    return block


@dataclass(slots=True)
class CodexRolloutSettings:
    path: Path
    model: str | None = field(default=None, init=False)
    effort: str | None = field(default=None, init=False)
    _offset: int = field(default=0, init=False)
    _file_id: tuple[int, int] | None = field(default=None, init=False)

    def _observe(self, row: FileRow) -> None:
        payload = row.row.get("payload")
        if not is_object_dict(payload):
            return
        match row.row.get("type"):
            case "event_msg" if payload.get("type") == "thread_settings_applied":
                settings = payload.get("thread_settings")
                if is_object_dict(settings):
                    self.model = _nonempty_str(settings.get("model")) or self.model
                    if "reasoning_effort" in settings:
                        self.effort = validated_reasoning_effort(settings.get("reasoning_effort"))
            case "turn_context" if self.model is None:
                self.model = _nonempty_str(payload.get("model"))
            case _:
                return

    def refresh(self) -> None:
        """Read the rows added since the last call; a missing or unreadable file changes nothing."""
        try:
            info = self.path.stat()
            file_id = (info.st_dev, info.st_ino)
            if self._file_id != file_id or info.st_size < self._offset:
                self.model = self.effort = None
                self._file_id, self._offset = file_id, 0
            while self._offset < info.st_size:
                block = _read_block(self.path, self._offset, info.st_size)
                if block.end == self._offset:
                    break
                for row in block.rows:
                    self._observe(row)
                self._offset = block.end
        except (OSError, RecordReadBudgetError, ValueError) as error:
            _log.debug("Codex rollout settings unavailable (%s)", type(error).__name__)
