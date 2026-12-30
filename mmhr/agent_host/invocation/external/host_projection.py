"""External-harness record follower (step 9, part 2a).

The CLI record is the truth for an external turn. `scan_external_record` reads a session record
into its input-bearing turns.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

import zstandard

from base.api_contracts.runtime.agent.runtime_locators import RecordHarness
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.transcript.input_store import (
    LEDGER_NAME,
    BoundInput,
    SentInput,
    decode_ledger_entry,
)
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurnStatus,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projection_gap,
)
from mmhr.agent_host.invocation.provider.records.agy_record import (
    AgyRecordAnalysis,
    AgyTerminalReason,
    agy_record_signature,
    scan_agy_context,
    scan_agy_record,
)
from mmhr.agent_host.invocation.provider.records.claude_record import (
    ClaudeRecordContext,
    claude_record_signature,
    scan_claude_context,
    scan_claude_record,
)
from mmhr.agent_host.invocation.provider.records.codex_record import (
    CodexRecordAnalysis,
    codex_record_signature,
    scan_codex_context,
    scan_codex_record,
)
from mmhr.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysis,
    RecordAnalysisBatch,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    read_delivery_batches,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_inbox_operation_ids,
)

__all__ = [
    "ExternalRecordSource",
    "discover_external_sessions",
    "external_record_signature",
    "read_discovery_key_scope",
    "scan_external_record",
    "startup_external_scan",
    "verify_external_turn",
]

type ExternalHarness = RecordHarness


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


def external_record_signature(
    source: ExternalRecordSource, session_id: str
) -> tuple[int, ...] | None:
    """Stat identity of one session's provider record; None when the provider holds no record."""
    match source.harness:
        case "claude_code":
            return claude_record_signature(
                source.provider_home, _claude_workspace(source), session_id
            )
        case "codex":
            return codex_record_signature(source.provider_home, session_id)
        case "antigravity":
            return agy_record_signature(source.provider_home, session_id)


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
    match source.harness:
        case "claude_code":
            context, scan = scan_claude_record(
                source.provider_home,
                _claude_workspace(source),
                session_id,
                tuple(dict.fromkeys(input_keys)),
                now=now,
                writer_alive=writer_alive,
            )
        case "codex":
            context, scan = scan_codex_record(
                source.provider_home,
                session_id,
                tuple(dict.fromkeys(input_keys)),
                now=now,
                writer_alive=writer_alive,
            )
        case "antigravity":
            context, scan = scan_agy_record(
                source.provider_home,
                session_id,
                tuple(dict.fromkeys(input_keys)),
                now=now,
                writer_alive=writer_alive,
                live_stop_reasons=live_stop_reasons,
            )
    return _with_absence(scan, context, input_keys, writer_alive=writer_alive)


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
            source.harness,
            session_id,
            record,
            f"{type(error).__name__}: {error}",
            now,
            input_keys=None,
        )
        return RecordScan(gaps=(gap,))
    match context:
        case ClaudeRecordContext():
            scan = scan_claude_context(context, now=now, writer_alive=writer_alive)
        case CodexRecordAnalysis():
            scan = scan_codex_context(context, now=now, writer_alive=writer_alive)
        case AgyRecordAnalysis():
            scan = scan_agy_context(context, now=now, writer_alive=writer_alive)
        case None:
            # A missing record provides no verified absence for any input.
            return RecordScan()
    return _with_absence(scan, context, input_keys, writer_alive=writer_alive)


def _with_absence(
    scan: RecordScan,
    context: RecordAnalysis | None,
    input_keys: Sequence[str],
    *,
    writer_alive: bool,
) -> RecordScan:
    if writer_alive or context is None or not context.complete:
        return scan
    observed = context.ledger.consumed
    if isinstance(context, AgyRecordAnalysis):
        if context.journal.error is not None:
            return scan
        # A sent input can have reached the CLI without a recorded native row binding yet.
        observed |= context.journal.offered_keys | context.journal.refs_by_key.keys()
    return replace(scan, verified_absent=frozenset(input_keys) - observed)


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


def read_discovery_key_scope(conn: Connection, agent: UUID) -> frozenset[str]:
    """The record keys that name an input of this Agent and of no other."""
    batches = frozenset(
        input_key
        for input_key, inbox_ids in read_delivery_batches(conn).items()
        if input_key == combined_input_key(agent, inbox_ids)
    )
    return batches.union(read_inbox_operation_ids(conn))


def _decode_agy_ledger_row(
    raw_line: bytes, *, terminated: bool
) -> Mapping[str, object] | Literal["skip", "reject"]:
    if not raw_line.strip():
        return "skip"
    try:
        row = object_of(json.loads, raw_line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "skip" if not terminated else "reject"
    return row if is_object_dict(row) else "skip"


def _agy_entry_matches(
    row: Mapping[str, object],
    *,
    wanted_agent: str | None,
    scoped: frozenset[str],
) -> Literal["match", "skip", "reject"]:
    entry = decode_ledger_entry(row)
    if entry is None:
        return "skip"
    row_agent = row.get("agent_uuid")
    if row_agent is not None and (wanted_agent is None or row_agent != wanted_agent):
        return "reject"
    return "match" if isinstance(entry, SentInput | BoundInput) and entry.key in scoped else "skip"


def _agy_ledger_matches(
    ledger_path: Path,
    *,
    scoped: frozenset[str],
    agent: UUID | None,
) -> bool:
    wanted_agent = None if agent is None else str(agent)
    matched = False
    bytes_read = 0
    try:
        with ledger_path.open("rb") as handle:
            while raw_line := handle.readline(MAX_BLOCK_BYTES - bytes_read + 1):
                bytes_read += len(raw_line)
                if bytes_read > MAX_BLOCK_BYTES:
                    return False
                decoded = _decode_agy_ledger_row(raw_line, terminated=raw_line.endswith(b"\n"))
                if decoded == "reject":
                    return False
                if decoded == "skip":
                    continue
                verdict = _agy_entry_matches(decoded, wanted_agent=wanted_agent, scoped=scoped)
                if verdict == "reject":
                    return False
                matched = matched or verdict == "match"
    except OSError:
        return False
    return matched


def _agy_record_sessions(
    source: ExternalRecordSource,
    *,
    scoped: frozenset[str],
    agent: UUID | None,
) -> set[str]:
    root = source.provider_home / ".gemini" / "antigravity-cli" / "brain"
    if not root.is_dir() or not scoped:
        return set()
    sessions: set[str] = set()
    for directory in root.iterdir():
        if not directory.is_dir() or not _is_uuid(directory.name):
            continue
        ledger = directory / ".system_generated" / "logs" / LEDGER_NAME
        if _agy_ledger_matches(ledger, scoped=scoped, agent=agent):
            sessions.add(directory.name)
    return sessions


def discover_external_sessions(
    source: ExternalRecordSource, *, scoped_keys: Collection[str], agent: UUID | None = None
) -> tuple[str, ...]:
    """Sessions present in the provider record home that belong to this Agent's workspace."""
    if source.harness == "claude_code":
        sessions = _claude_record_sessions(source)
    elif source.harness == "codex":
        sessions = _codex_record_sessions(source)
    else:
        sessions = _agy_record_sessions(source, scoped=frozenset(scoped_keys), agent=agent)
    return tuple(sorted(sessions))


def startup_external_scan(
    source: ExternalRecordSource,
    keys: tuple[str, ...],
    known_sessions: Sequence[str],
    *,
    now: datetime,
    analyses: RecordAnalysisBatch,
    agent: UUID | None = None,
    scoped_keys: Collection[str] | None = None,
    bound_sessions: Collection[str] = (),
) -> RecordScan:
    """Scan the Agent's known sessions and discover first sends in existing provider records."""
    scoped = frozenset(keys if scoped_keys is None else scoped_keys)
    known = dict.fromkeys(known_sessions)
    discovered = discover_external_sessions(source, scoped_keys=scoped, agent=agent)
    sessions = dict.fromkeys((*bound_sessions, *known, *discovered))
    turns: list[TurnObservation] = []
    gaps: list[ProjectionGap] = []
    absent: set[str] = set()
    for session_id in sessions:
        scan = scan_external_record(source, session_id, keys, now=now, analyses=analyses)
        if session_id in bound_sessions:
            absent.update(scan.verified_absent)
        if (
            session_id in bound_sessions
            or session_id in known
            or any(scoped.intersection(turn.input_keys) for turn in scan.turns)
        ):
            turns.extend(scan.turns)
            # A global gap in another record does not describe inputs sent to the bound writer.
            gaps.extend(
                replace(gap, input_keys=())
                if gap.input_keys is None and session_id not in bound_sessions
                else gap
                for gap in scan.gaps
            )
    return RecordScan(tuple(turns), tuple(gaps), verified_absent=frozenset(absent))


def verify_external_turn(
    source: ExternalRecordSource,
    keys: Sequence[str],
    *,
    session_id: str,
    turn_key: str,
    now: datetime,
    analyses: RecordAnalysisBatch,
) -> None:
    """Verify that the provider record still holds the projected completed turn."""
    scan = scan_external_record(
        source, session_id, keys, now=now, writer_alive=True, analyses=analyses
    )
    if any(
        observation.turn_key == turn_key and observation.status is ProjectedTurnStatus.COMPLETED
        for observation in scan.turns
    ):
        return
    raise ValueError("The projected turn is missing from its provider record")
