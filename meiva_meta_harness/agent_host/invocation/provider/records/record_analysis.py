"""Session evidence shared by one scan and its projection batch."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import zstandard

from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedHarness

from .agy_record import AgyRecordAnalysis, analyze_agy_record
from .claude_record import ClaudeRecordContext, ClaudeRecordReader, follow_claude_record
from .codex_record import CodexRecordAnalysis, CodexRecordReader, follow_codex_record
from .record_reading import KeptReadings

type RecordAnalysis = AgyRecordAnalysis | ClaudeRecordContext | CodexRecordAnalysis
type RecordAnalysisKey = tuple[ProjectedHarness, Path, Path | None, str]
type AnalysisLoader = Callable[[RecordAnalysisKey, Sequence[str]], RecordAnalysis | None]


class RecordReadings:
    """How far this Host has read each record, so that the next read takes only what was added.

    Antigravity records are read whole: an input is bound to its row after the row was written.
    """

    def __init__(self) -> None:
        self._claude: KeptReadings[ClaudeRecordReader] = KeptReadings()
        self._codex: KeptReadings[CodexRecordReader] = KeptReadings()

    def load(self, key: RecordAnalysisKey, keys: Sequence[str]) -> RecordAnalysis | None:
        harness, home, workspace, session = key
        match harness:
            case "antigravity":
                return analyze_agy_record(home, session, keys)
            case "claude_code":
                if workspace is None:
                    raise ValueError("Claude workspace is missing")
                held = self._claude.take(key)
                claude = follow_claude_record(home, workspace, session, keys, held)
                if claude is None:
                    return None
                self._claude.keep(key, claude[1])
                return claude[0]
            case "codex":
                codex = follow_codex_record(home, session, keys, self._codex.take(key))
                if codex is None:
                    return None
                if codex[1] is not None:
                    self._codex.keep(key, codex[1])
                return codex[0]
            case _:
                raise ValueError(f"Unsupported external projection profile {harness!r}")


def load_record_analysis(key: RecordAnalysisKey, keys: Sequence[str]) -> RecordAnalysis | None:
    """One reading of a record that nothing reads again."""
    return RecordReadings().load(key, keys)


class RecordAnalysisBatch:
    """One reading of each record for a scan and its projection.

    An analysis names the rows of each turn and reads them from the record when they are needed. A
    record that grows meanwhile changes nothing here; the next batch reads what was added.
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
