"""External-harness record follower and projection reader (step 9, part 2a).

The CLI record is the truth for an external turn. `follow_external_record` scans a session record
once and writes its input-bearing turns into the projected-turn cache. `ExternalRecordReader`
answers reply, work and input-timestamp reads for a projected turn identity from the same parsed
record context, resolving work and timestamps per turn from its primary input.
"""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from typing import Literal
from uuid import UUID

import zstandard

from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.runtime_locators import RecordHarness
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.host_local import public_reply, public_reply_blocks
from meiva_meta_harness.agent_host.invocation.host_turn_projection import (
    ProjectedTurnEvidence,
    ProjectedTurnQuery,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnStatus,
    ProjectionFollow,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projection_gap,
)
from meiva_meta_harness.agent_host.invocation.provider.agy_record import (
    AgyRecordAnalysis,
    AgyTerminalReason,
    agy_record_signature,
    analyze_agy_record,
    read_agy_turn_input_timestamp,
    read_agy_turn_reply_blocks,
    read_agy_turn_reply_with_work,
    scan_agy_context,
    scan_agy_record,
)
from meiva_meta_harness.agent_host.invocation.provider.claude_record import (
    ClaudeHostRecordError,
    ClaudeRecordContext,
    claude_record_signature,
    load_claude_context,
    read_claude_turn_input_timestamp,
    read_claude_turn_reply,
    read_claude_turn_reply_with_work,
    scan_claude_context,
    scan_claude_record,
)
from meiva_meta_harness.agent_host.invocation.provider.codex_record import (
    CodexRecordAnalysis,
    analyze_codex_record,
    codex_record_signature,
    read_codex_turn_input_timestamp,
    read_codex_turn_reply,
    read_codex_turn_reply_with_work,
    scan_codex_context,
    scan_codex_record,
)
from meiva_meta_harness.agent_host.invocation.provider.record_analysis import RecordAnalysisBatch
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import read_delivery_batches
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    persist_record_scan,
    read_inbox_operation_ids,
    record_input_keys,
)

__all__ = [
    "ExternalRecordReader",
    "ExternalRecordSource",
    "discover_external_sessions",
    "follow_external_record",
    "scan_external_record",
    "startup_external_scan",
    "verify_external_turn",
]

type ExternalHarness = RecordHarness
type ReplyMode = Literal["naive", "prefix"]
type _Context = ClaudeRecordContext | CodexRecordAnalysis | AgyRecordAnalysis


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


def _scan_source(
    source: ExternalRecordSource,
    session_id: str,
    input_keys: Sequence[str],
    *,
    now: datetime,
    writer_alive: bool,
    live_stop_reasons: Mapping[str, AgyTerminalReason] | None,
) -> tuple[object | None, RecordScan]:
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
                live_stop_reasons=live_stop_reasons,
            )


def scan_external_record(
    source: ExternalRecordSource,
    session_id: str,
    input_keys: Sequence[str],
    *,
    now: datetime,
    writer_alive: bool = False,
    live_stop_reasons: Mapping[str, AgyTerminalReason] | None = None,
    analyses: RecordAnalysisBatch | None = None,
) -> RecordScan:
    """Read one session's record into closed input-bearing turns and record gaps."""
    if analyses is not None and live_stop_reasons is None:
        return _scan_batch(source, session_id, input_keys, now, analyses, writer_alive=writer_alive)
    return _scan_source(
        source,
        session_id,
        input_keys,
        now=now,
        writer_alive=writer_alive,
        live_stop_reasons=live_stop_reasons,
    )[1]


def _scan_batch(
    source: ExternalRecordSource,
    session_id: str,
    input_keys: Sequence[str],
    now: datetime,
    analyses: RecordAnalysisBatch,
    *,
    writer_alive: bool,
) -> RecordScan:
    try:
        context = analyses.get(
            (source.harness, source.provider_home, source.workspace, session_id),
            lambda: tuple(dict.fromkeys(input_keys)),
        )
    except (OSError, RuntimeError, TypeError, ValueError, zstandard.ZstdError) as error:
        record = {
            "antigravity": f"agy:record:{session_id}",
            "claude_code": "claude:record",
            "codex": f"codex:record:{session_id}",
        }[source.harness]
        gap = projection_gap(
            source.harness, session_id, record, f"{type(error).__name__}: {error}", now
        )
        return RecordScan(gaps=(gap,))
    match context:
        case ClaudeRecordContext():
            return scan_claude_context(context, now=now, writer_alive=writer_alive)
        case CodexRecordAnalysis():
            return scan_codex_context(context, now=now, writer_alive=writer_alive)
        case AgyRecordAnalysis():
            return scan_agy_context(context, now=now, writer_alive=writer_alive)
        case None:
            return RecordScan()


def _read_work(
    context: object,
    provider_turn_id: str,
    input_key: str | None,
    mode: ReplyMode | None,
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    match context:
        case ClaudeRecordContext():
            return read_claude_turn_reply_with_work(
                context, provider_turn_id, input_key, public_text=_public_text(mode)
            )
        case CodexRecordAnalysis():
            return read_codex_turn_reply_with_work(
                context, provider_turn_id, input_key, public_text=_public_text(mode)
            )
        case AgyRecordAnalysis():
            return read_agy_turn_reply_with_work(
                context,
                provider_turn_id,
                input_key,
                project_reply=(
                    (lambda blocks: public_reply_blocks(blocks, mode))
                    if mode is not None
                    else (lambda _blocks: None)
                ),
            )
        case _:
            raise ValueError("Unsupported projected record context")


def collect_external_work(
    source: ExternalRecordSource,
    context: object | None,
    turns: Sequence[TurnObservation],
    operations: Mapping[str, int],
    now: datetime,
    *,
    read_work: Callable[..., tuple[str | None, tuple[TimelineItem, ...]] | None] = _read_work,
    batches: Mapping[str, tuple[int, ...]] | None = None,
) -> tuple[dict[str, tuple[TimelineItem, ...]], list[ProjectionGap]]:
    work_steps: dict[str, tuple[TimelineItem, ...]] = {}
    gaps: list[ProjectionGap] = []
    for observed in turns:
        if (
            context is None
            or observed.status is not ProjectedTurnStatus.COMPLETED
            or any(
                key not in operations and (batches is None or key not in batches)
                for key in observed.input_keys
            )
        ):
            continue
        try:
            replay = read_work(
                context,
                observed.result.provider_turn_id,
                next(iter(observed.input_keys), None),
                None,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            gaps.append(
                projection_gap(
                    source.harness,
                    observed.result.session_id,
                    f"work:{observed.turn_key}",
                    f"{type(error).__name__}: {error}",
                    now,
                )
            )
            continue
        if replay is not None:
            work_steps[observed.turn_key] = replay[1]
    return work_steps, gaps


def follow_external_record(
    conn: Connection,
    source: ExternalRecordSource,
    session_id: str,
    *,
    now: datetime,
    writer_alive: bool = False,
    rebuild: bool = False,
    live_stop_reasons: Mapping[str, AgyTerminalReason] | None = None,
) -> ProjectionFollow:
    """Project the closed turns of one external session into the projected-turn store."""
    operations = read_inbox_operation_ids(conn)
    batches = read_delivery_batches(conn)
    keys = tuple(dict.fromkeys((*batches, *operations)))
    context, scan = _scan_source(
        source,
        session_id,
        keys,
        now=now,
        writer_alive=writer_alive,
        live_stop_reasons=live_stop_reasons,
    )
    work_steps, work_gaps = collect_external_work(
        source, context, scan.turns, operations, now, read_work=_read_work, batches=batches
    )
    return persist_record_scan(
        conn,
        RecordScan(scan.turns, (*scan.gaps, *work_gaps)),
        work_steps=work_steps,
        inbox_ids=operations,
        rebuild=rebuild,
        session=(source.harness, session_id),
        now=now,
    )


def _is_uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _codex_session_cwd(path: Path) -> str | None:
    try:
        with path.open("rb") as stream:
            line = stream.readline(256 * 1024)
        row = object_of(json.loads, line)
    except (OSError, ValueError):
        return None
    if not is_object_dict(row) or row.get("type") != "session_meta":
        return None
    payload = row.get("payload")
    if not is_object_dict(payload):
        return None
    cwd = payload.get("cwd")
    return cwd if isinstance(cwd, str) else None


def _claude_record_sessions(source: ExternalRecordSource) -> set[str]:
    if source.workspace is None:
        return set()
    directory = project_record_path(source.provider_home, source.workspace, "_").parent
    if not directory.is_dir():
        return set()
    return {path.stem for path in directory.glob("*.jsonl") if _is_uuid(path.stem)}


def _codex_record_sessions(source: ExternalRecordSource) -> set[str]:
    root = source.provider_home / "sessions"
    if not root.is_dir():
        return set()
    workspace = None if source.workspace is None else str(source.workspace)
    sessions: set[str] = set()
    for path in root.glob("*/*/*/rollout-*.jsonl"):
        session_id = path.stem[-36:]
        if not _is_uuid(session_id):
            continue
        cwd = _codex_session_cwd(path)
        if workspace is not None and cwd is not None and cwd != workspace:
            continue
        sessions.add(session_id)
    return sessions


def _agy_record_sessions(source: ExternalRecordSource, keys: Sequence[str]) -> set[str]:
    root = source.provider_home / ".gemini" / "antigravity-cli" / "brain"
    wanted = tuple(key for key in keys if key)
    if not root.is_dir() or not wanted:
        return set()
    sessions: set[str] = set()
    for directory in root.iterdir():
        if not directory.is_dir() or not _is_uuid(directory.name):
            continue
        ledger = directory / ".system_generated" / "logs" / "meiva-inputs.jsonl"
        try:
            text = ledger.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(key in text for key in wanted):
            sessions.add(directory.name)
    return sessions


def discover_external_sessions(
    source: ExternalRecordSource, *, keys: Sequence[str]
) -> tuple[str, ...]:
    """Sessions present in the provider record home that belong to this Agent's workspace."""
    if source.harness == "claude_code":
        sessions = _claude_record_sessions(source)
    elif source.harness == "codex":
        sessions = _codex_record_sessions(source)
    else:
        sessions = _agy_record_sessions(source, keys)
    return tuple(sorted(sessions))


def startup_external_scan(
    source: ExternalRecordSource,
    keys: tuple[str, ...],
    known_sessions: Sequence[str],
    *,
    now: datetime,
    analyses: RecordAnalysisBatch,
) -> RecordScan:
    """Scan the Agent's known sessions and discover first sends in existing provider records."""
    known = dict.fromkeys(known_sessions)
    sessions = dict.fromkeys((*known, *discover_external_sessions(source, keys=keys)))
    wanted = set(keys)
    turns: list[TurnObservation] = []
    gaps: list[ProjectionGap] = []
    for session_id in sessions:
        scan = scan_external_record(source, session_id, keys, now=now, analyses=analyses)
        linked = session_id in known or any(
            wanted.intersection(item.input_keys) for item in scan.turns
        )
        if linked:
            turns.extend(scan.turns)
        gaps.extend(scan.gaps)
    return RecordScan(tuple(turns), tuple(gaps))


def verify_external_turn(
    conn: Connection,
    source: ExternalRecordSource,
    *,
    session_id: str,
    turn_key: str,
    now: datetime,
) -> None:
    """Verify that the provider record still holds the projected completed turn."""
    keys = record_input_keys(conn)
    scan = scan_external_record(source, session_id, keys, now=now, writer_alive=True)
    if any(
        observation.turn_key == turn_key and observation.status is ProjectedTurnStatus.COMPLETED
        for observation in scan.turns
    ):
        return
    raise ValueError("The projected turn is missing from its provider record")


class ExternalRecordCache:
    """Bounded cache of parsed record contexts shared across reader instances."""

    def __init__(self, max_entries: int = 128) -> None:
        self._entries: OrderedDict[tuple[str, str], tuple[tuple[int, ...] | None, _Context]] = (
            OrderedDict()
        )
        self._lock = Lock()
        self._max_entries = max_entries

    def get(self, key: tuple[str, str], signature: tuple[int, ...] | None) -> _Context | None:
        with self._lock:
            found = self._entries.get(key)
            if found is None or found[0] != signature:
                return None
            self._entries.move_to_end(key)
            return found[1]

    def put(
        self,
        key: tuple[str, str],
        signature: tuple[int, ...] | None,
        context: _Context,
    ) -> None:
        with self._lock:
            self._entries[key] = (signature, context)
            self._entries.move_to_end(key)
            if len(self._entries) > self._max_entries:
                _ = self._entries.popitem(last=False)


class ExternalRecordReader(ProjectedTurnEvidence):
    """Reads reply, work and input timestamps for a projected turn from its record."""

    def __init__(
        self,
        conn: Connection,
        sources: dict[str, ExternalRecordSource] | None = None,
        *,
        cache: ExternalRecordCache | None = None,
    ) -> None:
        self._conn = conn
        self._sources = {} if sources is None else dict(sources)
        self._cache = ExternalRecordCache() if cache is None else cache

    def _signature(self, source: ExternalRecordSource, session_id: str) -> tuple[int, ...] | None:
        match source.harness:
            case "claude_code":
                return claude_record_signature(
                    source.provider_home, _claude_workspace(source), session_id
                )
            case "codex":
                return codex_record_signature(source.provider_home, session_id)
            case "antigravity":
                return agy_record_signature(source.provider_home, session_id)

    def _context(self, source: ExternalRecordSource, session_id: str) -> _Context:
        key = (source.harness, session_id)
        signature = self._signature(source, session_id)
        cached = self._cache.get(key, signature)
        if cached is not None:
            return cached
        keys = record_input_keys(self._conn)
        context: _Context | None
        match source.harness:
            case "claude_code":
                context = load_claude_context(
                    source.provider_home, _claude_workspace(source), session_id, keys
                )
                if context is None:
                    raise ClaudeHostRecordError("Claude session record is missing")
            case "codex":
                context = analyze_codex_record(source.provider_home, session_id, keys)
                if context is None:
                    raise ValueError("Codex rollout is missing")
            case "antigravity":
                context = analyze_agy_record(source.provider_home, session_id, keys)
                if context is None:
                    raise ValueError("Antigravity record is missing")
        self._cache.put(key, signature, context)
        return context

    def _input_keys(self, query: ProjectedTurnQuery) -> tuple[str, ...]:
        primary_id = query.inputs[0][0] if query.inputs else query.inbox_id
        primary = query.inputs[0][1] if query.inputs else query.inbox_operation_id
        keys = [] if primary is None else [primary]
        for key, ids in read_delivery_batches(self._conn).items():
            if primary_id in ids:
                keys.append(key)
        return tuple(dict.fromkeys(keys))

    def read_reply(self, query: ProjectedTurnQuery) -> str | None:
        turn = query.turn
        result = turn.result
        if turn.publication_id is None:
            return None
        source = self._sources.get(result.harness)
        mode = self._reply_mode(turn)
        if source is None or mode is None:
            return None
        context = self._context(source, result.session_id)
        match context:
            case ClaudeRecordContext():
                return public_reply(read_claude_turn_reply(context, result.provider_turn_id), mode)
            case CodexRecordAnalysis():
                return public_reply(read_codex_turn_reply(context, result.provider_turn_id), mode)
            case AgyRecordAnalysis():
                return public_reply_blocks(
                    read_agy_turn_reply_blocks(context, result.provider_turn_id), mode
                )

    def read_work(
        self, query: ProjectedTurnQuery
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        turn = query.turn
        result = turn.result
        source = self._sources.get(result.harness)
        if source is None:
            return None
        mode = self._reply_mode(turn) if turn.publication_id is not None else None
        context = self._context(source, result.session_id)
        for key in self._input_keys(query) or (None,):
            replay = _read_work(context, result.provider_turn_id, key, mode)
            if replay is not None:
                return replay
        return None

    def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
        turn = query.turn
        result = turn.result
        source = self._sources.get(result.harness)
        if source is None:
            return None
        context = self._context(source, result.session_id)
        for primary in self._input_keys(query):
            found = self._input_timestamp(context, result.provider_turn_id, primary)
            if found is not None:
                return found
        return None

    def _input_timestamp(
        self, context: _Context, provider_turn_id: str, primary: str
    ) -> str | None:
        match context:
            case ClaudeRecordContext():
                return read_claude_turn_input_timestamp(context, provider_turn_id, primary)
            case CodexRecordAnalysis():
                return read_codex_turn_input_timestamp(context, provider_turn_id, primary)
            case AgyRecordAnalysis():
                return read_agy_turn_input_timestamp(context, provider_turn_id, primary)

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
