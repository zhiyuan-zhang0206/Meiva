"""External-harness record follower and projection reader (step 9, part 2a).

The CLI record is the truth for an external turn. `follow_external_record` scans a session record
and writes its input-bearing turns into the projected-turn cache. `ExternalRecordReader` answers
reply, work and input-timestamp reads for a projected turn identity from the same record.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal

from base.agents.history.runtime_locators import RecordHarness
from base.agents.history.timeline_item import TimelineItem
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_turn_projection import (
    ProjectedTurn,
    ProjectedTurnEvidence,
    ProjectedTurnQuery,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionFollow,
    RecordScan,
    persist_record_scan,
    read_inbox_operation_ids,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    TurnObservation,
    projection_gap,
)
from services.agent_runner.agent_host.invocation.provider.agy_projection import (
    AgyRecordAnalysis,
    AgyTurn,
    agy_evidence,
    agy_turn_for_identity,
    analyze_agy_record,
    scan_agy_record,
)
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyHostRecord,
    read_agy_input_timestamp,
    read_agy_reply_blocks,
    read_agy_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeHostRecord,
    ClaudeHostRecordError,
    ClaudeRecordContext,
    claude_turn_evidence,
    claude_turn_for_identity,
    load_claude_context,
    read_claude_input_timestamp,
    read_claude_reply_with_work,
    read_host_reply,
    scan_claude_record,
)
from services.agent_runner.agent_host.invocation.provider.codex_projection import (
    CodexRecordAnalysis,
    analyze_codex_record,
    codex_turn_evidence,
    codex_turn_for_identity,
    scan_codex_record,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexHostRecord,
    read_codex_host_reply,
    read_codex_input_timestamp,
    read_codex_reply_with_work,
)

from .reply import public_reply, public_reply_blocks

__all__ = [
    "ExternalRecordReader",
    "ExternalRecordSource",
    "follow_external_record",
    "scan_external_record",
]

type ExternalHarness = RecordHarness
type ReplyMode = Literal["naive", "prefix"]


@dataclass(frozen=True, slots=True)
class ExternalRecordSource:
    """Where an external harness keeps its session record for one Agent."""

    harness: ExternalHarness
    provider_home: Path
    workspace: Path | None = None

    def __post_init__(self) -> None:
        if self.harness not in ("claude_code", "codex", "antigravity"):
            raise ValueError(f"Not an external record harness: {self.harness!r}")
        if not self.provider_home.is_absolute():
            raise ValueError("An external provider home must be absolute")
        if self.harness == "claude_code":
            if self.workspace is None or not self.workspace.is_absolute():
                raise ValueError("A Claude record needs the Agent's absolute workspace")
        elif self.workspace is not None and not self.workspace.is_absolute():
            raise ValueError("An external workspace must be absolute")


def _claude_workspace(source: ExternalRecordSource) -> Path:
    if source.workspace is None:
        raise ValueError("A Claude record source needs its workspace")
    return source.workspace


def scan_external_record(
    source: ExternalRecordSource,
    session_id: str,
    input_keys: Sequence[str],
    *,
    now: datetime,
    writer_alive: bool = False,
) -> RecordScan:
    """Read one session's record into closed input-bearing turns and CLI-origin turns."""
    keys = tuple(dict.fromkeys(input_keys))
    match source.harness:
        case "claude_code":
            return scan_claude_record(
                source.provider_home,
                _claude_workspace(source),
                session_id,
                keys,
                now=now,
                writer_alive=writer_alive,
            )
        case "codex":
            return scan_codex_record(
                source.provider_home,
                session_id,
                keys,
                now=now,
                writer_alive=writer_alive,
            )
        case "antigravity":
            return scan_agy_record(
                source.provider_home,
                session_id,
                keys,
                now=now,
                writer_alive=writer_alive,
            )


def follow_external_record(
    conn: Connection,
    source: ExternalRecordSource,
    session_id: str,
    *,
    now: datetime,
    writer_alive: bool = False,
    rebuild: bool = False,
) -> ProjectionFollow:
    """Project the closed turns of one external session into the projected-turn store."""
    operations = read_inbox_operation_ids(conn)
    scan = scan_external_record(
        source,
        session_id,
        tuple(operations),
        now=now,
        writer_alive=writer_alive,
    )
    reader = ExternalRecordReader(conn, {source.harness: source})
    work_steps: dict[str, tuple[TimelineItem, ...]] = {}
    gaps = list(scan.gaps)
    turns: list[TurnObservation] = []
    for observed in scan.turns:
        if not observed.input_keys or observed.status is not ProjectedTurnStatus.COMPLETED:
            turns.append(observed)
            continue
        if any(key not in operations for key in observed.input_keys):
            turns.append(observed)
            continue
        pairs = tuple((operations[key], key) for key in observed.input_keys)
        turn = ProjectedTurn(
            observed.turn_key,
            observed.status,
            observed.result,
            None,
            observed.failure_reason,
            observed.failure_detail,
            observed.started_at,
            observed.ended_at,
        )
        query = ProjectedTurnQuery(turn, pairs[0][0], pairs[0][1], pairs)
        try:
            replay = reader.read_work(query)
        except (OSError, RuntimeError, ValueError) as error:
            gaps.append(
                projection_gap(
                    source.harness,
                    session_id,
                    f"work:{observed.turn_key}",
                    f"{type(error).__name__}: {error}",
                    now,
                )
            )
            continue
        if replay is not None:
            work_steps[observed.turn_key] = replay[1]
        turns.append(observed)
    return persist_record_scan(
        conn,
        RecordScan(tuple(turns), tuple(gaps)),
        work_steps=work_steps,
        inbox_ids=operations,
        rebuild=rebuild,
        session=(source.harness, session_id),
        now=now,
    )


class ExternalRecordReader(ProjectedTurnEvidence):
    """Reads reply, work and input timestamps for a projected turn from its record."""

    def __init__(
        self, conn: Connection, sources: dict[str, ExternalRecordSource] | None = None
    ) -> None:
        self._conn = conn
        self._sources = {} if sources is None else dict(sources)
        self._contexts: dict[tuple[str, str, tuple[str, ...]], object] = {}
        self._evidence: dict[tuple[str, str, str], object] = {}

    def _operations(self) -> tuple[str, ...]:
        return tuple(read_inbox_operation_ids(self._conn))

    def _claude_context(self, source: ExternalRecordSource, session_id: str) -> ClaudeRecordContext:
        keys = self._operations()
        cache_key = (source.harness, session_id, keys)
        cached = self._contexts.get(cache_key)
        if isinstance(cached, ClaudeRecordContext):
            return cached
        context = load_claude_context(
            source.provider_home, _claude_workspace(source), session_id, keys
        )
        if context is None:
            raise ClaudeHostRecordError("Claude session record is missing")
        self._contexts[cache_key] = context
        return context

    def _codex_analysis(self, source: ExternalRecordSource, session_id: str) -> CodexRecordAnalysis:
        keys = self._operations()
        cache_key = (source.harness, session_id, keys)
        cached = self._contexts.get(cache_key)
        if isinstance(cached, CodexRecordAnalysis):
            return cached
        analysis = analyze_codex_record(source.provider_home, session_id, keys)
        if analysis is None:
            raise ValueError("Codex rollout is missing")
        self._contexts[cache_key] = analysis
        return analysis

    def _agy_analysis(self, source: ExternalRecordSource, session_id: str) -> AgyRecordAnalysis:
        keys = self._operations()
        cache_key = (source.harness, session_id, keys)
        cached = self._contexts.get(cache_key)
        if isinstance(cached, AgyRecordAnalysis):
            return cached
        analysis = analyze_agy_record(source.provider_home, session_id, keys)
        if analysis is None:
            raise ValueError("Antigravity record is missing")
        self._contexts[cache_key] = analysis
        return analysis

    def _claude_evidence(
        self, source: ExternalRecordSource, result: ProjectedTurnResult
    ) -> ClaudeHostRecord:
        context = self._claude_context(source, result.session_id)
        turn = claude_turn_for_identity(context, result.provider_turn_id)
        key = (source.harness, result.session_id, result.provider_turn_id)
        cached = self._evidence.get(key)
        if isinstance(cached, ClaudeHostRecord):
            return cached
        evidence = claude_turn_evidence(context, turn)
        self._evidence[key] = evidence
        return evidence

    def _codex_evidence(
        self, source: ExternalRecordSource, result: ProjectedTurnResult
    ) -> CodexHostRecord:
        analysis = self._codex_analysis(source, result.session_id)
        turn = codex_turn_for_identity(analysis, result.provider_turn_id)
        key = (source.harness, result.session_id, result.provider_turn_id)
        cached = self._evidence.get(key)
        if isinstance(cached, CodexHostRecord):
            return cached
        evidence = codex_turn_evidence(analysis, turn.turn, turn.inputs)
        self._evidence[key] = evidence
        return evidence

    def _agy_evidence(
        self, source: ExternalRecordSource, result: ProjectedTurnResult
    ) -> tuple[AgyTurn, AgyHostRecord]:
        analysis = self._agy_analysis(source, result.session_id)
        turn = agy_turn_for_identity(analysis, result.provider_turn_id)
        if turn.origin != "input":
            raise ValueError("Antigravity projected turn is not an input turn")
        key = (source.harness, result.session_id, result.provider_turn_id)
        cached = self._evidence.get(key)
        if isinstance(cached, AgyHostRecord):
            return turn, cached
        evidence = agy_evidence(analysis, turn, turn.input_keys)
        self._evidence[key] = evidence
        return turn, evidence

    def read_reply(self, query: ProjectedTurnQuery) -> str | None:
        turn = query.turn
        result = turn.result
        if turn.publication_id is None:
            return None
        source = self._sources.get(result.harness)
        mode = self._reply_mode(turn)
        if source is None or mode is None:
            return None
        match result.harness:
            case "claude_code":
                evidence = self._claude_evidence(source, result)
                raw = read_host_reply(source.provider_home, _claude_workspace(source), evidence)
                return public_reply(raw, mode)
            case "codex":
                evidence = self._codex_evidence(source, result)
                raw = read_codex_host_reply(source.provider_home, evidence)
                return public_reply(raw, mode)
            case "antigravity":
                _turn, evidence = self._agy_evidence(source, result)
                blocks = read_agy_reply_blocks(source.provider_home, evidence)
                return public_reply_blocks(blocks, mode)
            case _:
                raise ValueError(f"Unsupported projected harness: {result.harness!r}")

    def read_work(
        self, query: ProjectedTurnQuery
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        turn = query.turn
        result = turn.result
        source = self._sources.get(result.harness)
        if source is None:
            return None
        mode = self._reply_mode(turn) if turn.publication_id is not None else None
        match result.harness:
            case "claude_code":
                evidence = self._claude_evidence(source, result)
                return read_claude_reply_with_work(
                    source.provider_home,
                    _claude_workspace(source),
                    evidence,
                    query.inbox_operation_id,
                    public_text=_public_text(mode),
                )
            case "codex":
                evidence = self._codex_evidence(source, result)
                return read_codex_reply_with_work(
                    source.provider_home,
                    evidence,
                    query.inbox_operation_id,
                    public_text=_public_text(mode),
                )
            case "antigravity":
                _turn, evidence = self._agy_evidence(source, result)
                return read_agy_reply_with_work(
                    source.provider_home,
                    evidence,
                    query.inbox_operation_id,
                    project_reply=(
                        (lambda blocks: public_reply_blocks(blocks, mode))
                        if mode is not None
                        else (lambda _blocks: None)
                    ),
                )
            case _:
                raise ValueError(f"Unsupported projected harness: {result.harness!r}")

    def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
        turn = query.turn
        result = turn.result
        source = self._sources.get(result.harness)
        if source is None:
            return None
        match result.harness:
            case "claude_code":
                evidence = self._claude_evidence(source, result)
                return read_claude_input_timestamp(
                    source.provider_home,
                    _claude_workspace(source),
                    evidence,
                    query.inbox_operation_id,
                )
            case "codex":
                evidence = self._codex_evidence(source, result)
                return read_codex_input_timestamp(
                    source.provider_home, evidence, query.inbox_operation_id
                )
            case "antigravity":
                _turn, evidence = self._agy_evidence(source, result)
                return read_agy_input_timestamp(
                    source.provider_home,
                    evidence,
                    query.inbox_operation_id,
                )
            case _:
                raise ValueError(f"Unsupported projected harness: {result.harness!r}")

    def _reply_mode(self, turn: ProjectedTurn) -> ReplyMode | None:
        if turn.publication_id is None:
            return None
        row = object_of(
            self._conn.execute(
                "SELECT mode FROM agent_publications WHERE id = ?", (turn.publication_id,)
            ).fetchone
        )
        match row:
            case (str() as mode,):
                if mode == "naive":
                    return "naive"
                if mode == "prefix":
                    return "prefix"
                raise ValueError("Invalid publication mode on a projected turn")
            case None:
                return None
            case _:
                raise ValueError("Invalid publication mode on a projected turn")


def _public_text(mode: ReplyMode | None) -> Callable[[str], str | None]:
    if mode is None:
        return lambda _text: None
    return lambda text: public_reply(text, mode)
