"""Session evidence shared by one scan and its projection batch."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import zstandard

from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedHarness

from .agy_record import AgyRecordAnalysis, analyze_agy_record
from .claude_record import ClaudeRecordContext, load_claude_context
from .codex_record import CodexRecordAnalysis, analyze_codex_record

type RecordAnalysis = AgyRecordAnalysis | ClaudeRecordContext | CodexRecordAnalysis
type RecordAnalysisKey = tuple[ProjectedHarness, Path, Path | None, str]
type AnalysisLoader = Callable[[RecordAnalysisKey, Sequence[str]], RecordAnalysis | None]


def load_record_analysis(key: RecordAnalysisKey, keys: Sequence[str]) -> RecordAnalysis | None:
    harness, home, workspace, session = key
    match harness:
        case "antigravity":
            return analyze_agy_record(home, session, keys)
        case "claude_code":
            if workspace is None:
                raise ValueError("Claude workspace is missing")
            return load_claude_context(home, workspace, session, keys)
        case "codex":
            return analyze_codex_record(home, session, keys)
        case _:
            raise ValueError(f"Unsupported external projection profile {harness!r}")


class RecordAnalysisBatch:
    """One reading of each record for a scan and its projection.

    An analysis holds all it needs from its record, so a record that grows meanwhile changes
    nothing here. The next batch reads what was added.
    """

    def __init__(self, load: AnalysisLoader) -> None:
        self._load = load
        self._keys: tuple[str, ...] | None = None
        self._sessions: dict[RecordAnalysisKey, RecordAnalysis | Exception | None] = {}

    def get(
        self, key: RecordAnalysisKey, input_keys: Callable[[], tuple[str, ...]]
    ) -> RecordAnalysis | None:
        if key not in self._sessions:
            self._sessions[key] = self._read(key, input_keys)
        saved = self._sessions[key]
        if isinstance(saved, Exception):
            raise saved.with_traceback(None)
        return saved

    def clear(self) -> None:
        """Release parsed records at the end of the batch."""
        self._sessions.clear()
        self._keys = None

    def _read(
        self, key: RecordAnalysisKey, input_keys: Callable[[], tuple[str, ...]]
    ) -> RecordAnalysis | Exception | None:
        try:
            if self._keys is None:
                self._keys = input_keys()
            return self._load(key, self._keys)
        except (OSError, RuntimeError, TypeError, ValueError, zstandard.ZstdError) as error:
            return error
