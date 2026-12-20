"""Session evidence shared by one scan and its projection batch."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import zstandard

from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedHarness

from .agy_record import AgyRecordAnalysis, agy_record_signature, analyze_agy_record
from .claude_record import ClaudeRecordContext, claude_record_signature, load_claude_context
from .codex_record import CodexRecordAnalysis, analyze_codex_record, codex_record_signature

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


def _signature(key: RecordAnalysisKey) -> tuple[int, ...] | None:
    harness, home, workspace, session = key
    match harness:
        case "antigravity":
            return agy_record_signature(home, session)
        case "claude_code":
            if workspace is None:
                raise ValueError("Claude workspace is missing")
            return claude_record_signature(home, workspace, session)
        case "codex":
            return codex_record_signature(home, session)
        case _:
            raise ValueError(f"Unsupported external projection profile {harness!r}")


@dataclass(frozen=True, slots=True)
class _SignedAnalysis:
    signature: tuple[int, ...] | None
    analysis: RecordAnalysis | None


class RecordAnalysisBatch:
    """Reuse record evidence while its transcript and input journal still match."""

    def __init__(self, load: AnalysisLoader) -> None:
        self._load = load
        self._keys: tuple[str, ...] | None = None
        self._sessions: dict[RecordAnalysisKey, _SignedAnalysis | Exception] = {}

    def get(
        self, key: RecordAnalysisKey, input_keys: Callable[[], tuple[str, ...]]
    ) -> RecordAnalysis | None:
        saved = self._sessions.get(key)
        if saved is None:
            saved = self._read(key, input_keys)
            self._sessions[key] = saved
        if isinstance(saved, Exception):
            raise saved.with_traceback(None)
        if saved.signature != _signature(key):
            error = ValueError("Provider record changed during projection")
            self._sessions[key] = error
            raise error
        return saved.analysis

    def clear(self) -> None:
        """Release parsed records at the end of the batch."""
        self._sessions.clear()
        self._keys = None

    def _read(
        self, key: RecordAnalysisKey, input_keys: Callable[[], tuple[str, ...]]
    ) -> _SignedAnalysis | Exception:
        try:
            signature = _signature(key)
            if self._keys is None:
                self._keys = input_keys()
            return _SignedAnalysis(signature, self._load(key, self._keys))
        except (OSError, RuntimeError, TypeError, ValueError, zstandard.ZstdError) as error:
            return error
