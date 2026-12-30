# meiva:note
# Single-pass read-only scanner for local `state/agents/*/agent.db` and `host.db` activity over
# one half-open UTC window `(since, effective_until]` (`<= effective_until` when `since is None`).
# Opens databases exclusively through `AGENT_DB.read_if_installed` / `HOST_DB.read_if_installed`
# and never mutates schema or rows.

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Literal
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.host.agents.peer_activity import HostPeerActivity
from base.host.boundary.untyped import object_of
from mmhr.domain.inbox.inline_questions import inputs_after_inline_questions
from mmhr.domain.inbox.peer_activity import (
    PeerActivityScan,
    PeerAgentIdentity,
    PeerWindow,
    read_peer_registry,
)
from mmhr.storage.schemas.agent import AGENT_DB
from mmhr.storage.schemas.host import HOST_DB

_log = logging.getLogger(__name__)

# Slack subtracted from `since` before skipping an untouched agent.db by mtime.
_MTIME_SLACK_S = 60.0
# Per-turn duration clamp to keep zombie turns or clock jumps from skewing work totals.
MAX_TURN_WORK_SECONDS = 7200.0
# How long after a harness-started turn's last record row the input that preempted it may begin its
# own turn. Observed preempting inputs began at most 13 s after that row; after a real cut the next
# input turn began minutes later or never.
_PREEMPTING_INPUT_WINDOW = timedelta(seconds=30)

type LocalUserMessageKind = Literal["user", "question_answer"]
type LocalFailedTurnStatus = Literal["failed", "interrupted"]

_INBOX_ROWS: TypeAdapter[list[tuple[int, str, str, LocalUserMessageKind, str, str | None]]] = (
    TypeAdapter(list[tuple[int, str, str, LocalUserMessageKind, str, str | None]])
)
_TURN_ROWS: TypeAdapter[
    list[tuple[str, Literal["input", "harness"], str, str | None, str | None]]
] = TypeAdapter(list[tuple[str, Literal["input", "harness"], str, str | None, str | None]])
_OPEN_INPUT_TURN_ROW: TypeAdapter[tuple[str | None] | None] = TypeAdapter(tuple[str | None] | None)
_USAGE_ROWS: TypeAdapter[list[tuple[str, int, int, int, int, int | None, float | None]]] = (
    TypeAdapter(list[tuple[str, int, int, int, int, int | None, float | None]])
)
_LABEL_ROW: TypeAdapter[tuple[str | None]] = TypeAdapter(tuple[str | None])
_REGISTRY_ROWS: TypeAdapter[list[tuple[str]]] = TypeAdapter(list[tuple[str]])


@dataclass(frozen=True, slots=True)
class LocalUserMessage:
    agent: UUID
    inbox_id: int
    kind: LocalUserMessageKind
    principal: str
    operation_key: str
    received_at: datetime
    text: str
    label: str | None
    after_inline_question: bool = False


@dataclass(frozen=True, slots=True)
class _TurnRow:
    agent: UUID
    label: str | None
    turn_key: str
    failure: LocalFailedTurnStatus | None
    started_at: datetime | None
    ended_at: datetime


@dataclass(frozen=True, slots=True)
class _UsageRow:
    agent: UUID
    label: str | None
    occurred_at: datetime
    calls: int
    tokens_in: int
    tokens_out: int
    tokens_reasoning: int
    cache_read: int
    cost_usd: float


@dataclass(frozen=True, slots=True)
class LocalHostMetrics:
    user_messages: int
    spawned_agents: int
    turns: int
    failed_turns: int
    active_work_seconds: float
    model_calls: int
    tokens_in: int
    tokens_out: int
    tokens_reasoning: int
    cache_read: int
    cost_usd: float
    messages_truncated: bool


@dataclass(frozen=True, slots=True)
class LocalAgentActivity:
    agent: UUID
    label: str | None
    user_messages: int
    turns: int
    failed_turns: int
    active_work_seconds: float
    model_calls: int
    tokens_in: int
    tokens_out: int
    cache_read: int
    cost_usd: float


@dataclass(frozen=True, slots=True)
class LocalFailedTurn:
    agent: UUID
    label: str | None
    turn_key: str
    status: LocalFailedTurnStatus
    started_at: datetime | None
    ended_at: datetime


@dataclass(frozen=True, slots=True)
class LocalFleetActivityRead:
    effective_until: datetime
    messages: tuple[LocalUserMessage, ...]
    metrics: LocalHostMetrics
    top_agents: tuple[LocalAgentActivity, ...]
    failed_turns: tuple[LocalFailedTurn, ...]
    peer_activity: HostPeerActivity | None = None


@dataclass(slots=True)
class _AgentTotals:
    label: str | None
    user_messages: int = 0
    turns: int = 0
    failed_turns: int = 0
    active_work_seconds: float = 0.0
    model_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cost_usd: float = 0.0


@dataclass(slots=True)
class _ScannedDb:
    messages: list[LocalUserMessage]
    turns: list[_TurnRow]
    usage: list[_UsageRow]


def _no_label(_agent: UUID) -> str | None:
    return None


def _no_alias(_agent: UUID) -> int | None:
    return None


def _parse_agent_dir(name: str) -> UUID | None:
    try:
        return UUID(name)
    except ValueError:
        return None


def _parse_utc(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _uuid7_timestamp(agent: UUID) -> datetime | None:
    if agent.version != 7:
        return None
    return datetime.fromtimestamp((agent.int >> 80) / 1000.0, tz=UTC)


def _in_window(ts: datetime, since_utc: datetime | None, until_utc: datetime) -> bool:
    if ts > until_utc:
        return False
    return since_utc is None or ts > since_utc


def _latest_mtime(db: Path) -> float | None:
    try:
        mtime = db.stat().st_mtime
    except OSError:
        return None
    try:
        wal_mtime = db.with_name("agent.db-wal").stat().st_mtime
    except OSError:
        return mtime
    return max(mtime, wal_mtime)


def _read_effective_label(conn: Connection, birth: str | None) -> str | None:
    row = object_of(conn.execute("SELECT label FROM user_agent_label").fetchone)
    if row is None:
        return birth
    (override,) = _LABEL_ROW.validate_python(row, strict=True)
    return override


def _parse_inbox_rows(
    conn: Connection,
    agent: UUID,
    label: str | None,
    inbox_rows: list[tuple[int, str, str, LocalUserMessageKind, str, str | None]],
    *,
    since_utc: datetime | None,
    upper_utc: datetime,
) -> list[LocalUserMessage]:
    messages: list[LocalUserMessage] = []
    previous_input: datetime | None = None
    for inbox_id, principal, operation_key, kind, content, raw_received_at in inbox_rows:
        if raw_received_at is None:
            continue
        received_at = _parse_utc(raw_received_at)
        if received_at is None:
            _log.warning(
                "Skipping host_inbox row %s of agent %s with invalid received_at",
                inbox_id,
                agent,
            )
            continue
        if since_utc is not None and received_at <= since_utc:
            previous_input = (
                received_at if previous_input is None else max(previous_input, received_at)
            )
            continue
        if received_at > upper_utc:
            continue
        messages.append(
            LocalUserMessage(
                agent=agent,
                inbox_id=inbox_id,
                kind=kind,
                principal=principal,
                operation_key=operation_key,
                received_at=received_at,
                text=content,
                label=label,
            )
        )
    messages.sort(key=lambda message: (message.received_at, message.inbox_id))
    following_questions = inputs_after_inline_questions(
        conn, [message.received_at for message in messages], previous_input
    )
    for index in following_questions:
        if messages[index].kind == "user":
            messages[index] = replace(messages[index], after_inline_question=True)
    return messages


def _turn_failure(
    origin: Literal["input", "harness"],
    status: str,
    started_at: datetime | None,
    ended_at: datetime,
    input_starts: list[datetime],
) -> LocalFailedTurnStatus | None:
    if status == "failed":
        return "failed"
    if status != "interrupted":
        return None
    # A new input cuts short a turn the harness started by itself: normal, not a failure.
    if (
        origin == "harness"
        and started_at is not None
        and any(started_at < start <= ended_at + _PREEMPTING_INPUT_WINDOW for start in input_starts)
    ):
        return None
    return "interrupted"


def _parse_turn_rows(
    agent: UUID,
    label: str | None,
    turn_rows: list[tuple[str, Literal["input", "harness"], str, str | None, str | None]],
    open_input_started: str | None,
    *,
    since_utc: datetime | None,
    upper_utc: datetime,
) -> list[_TurnRow]:
    raw_starts = [started for _, origin, _, started, _ in turn_rows if origin == "input"]
    input_starts = [
        start
        for raw in (*raw_starts, open_input_started)
        if raw is not None and (start := _parse_utc(raw)) is not None
    ]
    turns: list[_TurnRow] = []
    for turn_key, origin, status, raw_started, raw_ended in turn_rows:
        if raw_ended is None:
            continue
        ended_at = _parse_utc(raw_ended)
        if ended_at is None or not _in_window(ended_at, since_utc, upper_utc):
            continue
        started_at = None if raw_started is None else _parse_utc(raw_started)
        failure = _turn_failure(origin, status, started_at, ended_at, input_starts)
        turns.append(_TurnRow(agent, label, turn_key, failure, started_at, ended_at))
    return turns


def _parse_usage_rows(
    agent: UUID,
    label: str | None,
    usage_rows: list[tuple[str, int, int, int, int, int | None, float | None]],
    *,
    since_utc: datetime | None,
    upper_utc: datetime,
) -> list[_UsageRow]:
    usage: list[_UsageRow] = []
    for (
        raw_occurred,
        calls,
        tokens_in,
        tokens_out,
        tokens_reasoning,
        cache_read,
        cost_usd,
    ) in usage_rows:
        occurred_at = _parse_utc(raw_occurred)
        if occurred_at is None or not _in_window(occurred_at, since_utc, upper_utc):
            continue
        usage.append(
            _UsageRow(
                agent=agent,
                label=label,
                occurred_at=occurred_at,
                calls=calls,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_reasoning=tokens_reasoning,
                cache_read=0 if cache_read is None else cache_read,
                cost_usd=0.0 if cost_usd is None else float(cost_usd),
            )
        )
    return usage


def _read_agent_db(
    db: Path,
    agent: UUID,
    *,
    since_utc: datetime | None,
    upper_utc: datetime,
    timeout_s: float,
    birth_label: Callable[[UUID], str | None],
    peer: PeerActivityScan | None,
) -> _ScannedDb:
    with AGENT_DB.read_if_installed(db, timeout_s=timeout_s) as conn:
        if conn is None:
            return _ScannedDb([], [], [])
        label = _read_effective_label(conn, birth_label(agent))
        raw_inbox = conn.execute(
            """
            SELECT id, principal, operation_key, kind, content, received_at
            FROM host_inbox
            WHERE kind IN ('user', 'question_answer')
            ORDER BY id ASC
            """
        ).fetchall
        inbox_rows = _INBOX_ROWS.validate_python(object_of(raw_inbox), strict=True)
        messages = _parse_inbox_rows(
            conn, agent, label, inbox_rows, since_utc=since_utc, upper_utc=upper_utc
        )
        raw_turns = conn.execute(
            "SELECT turn_key, origin, status, started_at, ended_at FROM host_projected_turns"
        ).fetchall
        turn_rows = _TURN_ROWS.validate_python(object_of(raw_turns), strict=True)
        # A turn joins `host_projected_turns` only when it ends, so the preempting one may still be here.
        raw_open = conn.execute(
            "SELECT started_at FROM host_open_turn WHERE json_array_length(inbox_ids) > 0"
        ).fetchone
        open_row = _OPEN_INPUT_TURN_ROW.validate_python(object_of(raw_open), strict=True)
        raw_usage = conn.execute(
            """
            SELECT occurred_at, calls, tokens_in, tokens_out, tokens_reasoning,
                   cache_read, cost_usd
            FROM host_llm_usage_ledger
            """
        ).fetchall
        usage_rows = _USAGE_ROWS.validate_python(object_of(raw_usage), strict=True)
        if peer is not None:
            try:
                peer.read(conn, agent, label)
            except (SQLiteError, ValueError) as exc:
                peer.unreadable += 1
                _log.warning("Skipping peer activity for %s: %s", agent, type(exc).__name__)

    return _ScannedDb(
        messages,
        _parse_turn_rows(
            agent,
            label,
            turn_rows,
            None if open_row is None else open_row[0],
            since_utc=since_utc,
            upper_utc=upper_utc,
        ),
        _parse_usage_rows(agent, label, usage_rows, since_utc=since_utc, upper_utc=upper_utc),
    )


def _read_activity_registry(
    host_db_path: Path | None, *, include_peer: bool, timeout_s: float
) -> tuple[list[tuple[str]], dict[UUID, PeerAgentIdentity], int]:
    if host_db_path is None:
        return [], {}, 0
    try:
        with HOST_DB.read_if_installed(host_db_path, timeout_s=timeout_s) as conn:
            if conn is None:
                return [], {}, 0
            raw = conn.execute("SELECT agent_uuid FROM host_agent_registry").fetchall
            rows = _REGISTRY_ROWS.validate_python(object_of(raw), strict=True)
            if include_peer:
                try:
                    return rows, read_peer_registry(conn), 0
                except (SQLiteError, ValueError) as exc:
                    _log.warning("Skipping peer activity registry: %s", type(exc).__name__)
                    return rows, {}, 1
            return rows, {}, 0
    except (OSError, SQLiteError, ValueError, RuntimeError) as exc:
        _log.warning("Skipping unreadable host.db %s: %s", host_db_path, type(exc).__name__)
        return [], {}, 1


def _count_spawned_agents(
    rows: list[tuple[str]],
    *,
    since_utc: datetime | None,
    until_utc: datetime,
    exclude: frozenset[UUID],
) -> int:
    count = 0
    for (raw_uuid,) in rows:
        agent = _parse_agent_dir(raw_uuid)
        if agent is None or agent in exclude:
            continue
        born_at = _uuid7_timestamp(agent)
        if born_at is not None and _in_window(born_at, since_utc, until_utc):
            count += 1
    return count


def _empty_read(effective_until: datetime) -> LocalFleetActivityRead:
    return LocalFleetActivityRead(
        effective_until=effective_until,
        messages=(),
        metrics=LocalHostMetrics(
            user_messages=0,
            spawned_agents=0,
            turns=0,
            failed_turns=0,
            active_work_seconds=0.0,
            model_calls=0,
            tokens_in=0,
            tokens_out=0,
            tokens_reasoning=0,
            cache_read=0,
            cost_usd=0.0,
            messages_truncated=False,
        ),
        top_agents=(),
        failed_turns=(),
    )


def _turn_work_seconds(turn: _TurnRow) -> float:
    if turn.started_at is None:
        return 0.0
    return min(max((turn.ended_at - turn.started_at).total_seconds(), 0.0), MAX_TURN_WORK_SECONDS)


def _agent_bucket(
    buckets: dict[UUID, _AgentTotals], agent: UUID, label: str | None
) -> _AgentTotals:
    bucket = buckets.get(agent)
    if bucket is None:
        bucket = _AgentTotals(label=label)
        buckets[agent] = bucket
    return bucket


def _scan_agent_dbs(
    agent_state_dir: Path,
    *,
    since_utc: datetime | None,
    upper_utc: datetime,
    exclude_agents: frozenset[UUID],
    timeout_s: float,
    birth_label: Callable[[UUID], str | None],
    peer: PeerActivityScan | None,
) -> _ScannedDb:
    scan_since = peer.window.lower if peer is not None else since_utc
    cutoff_mtime = None if scan_since is None else scan_since.timestamp() - _MTIME_SLACK_S
    all_messages: list[LocalUserMessage] = []
    all_turns: list[_TurnRow] = []
    all_usage: list[_UsageRow] = []
    if not agent_state_dir.is_dir():
        return _ScannedDb(all_messages, all_turns, all_usage)
    try:
        entries = sorted(agent_state_dir.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        if peer is not None:
            peer.unreadable += 1
        _log.warning(
            "Could not scan agent state directory %s: %s",
            agent_state_dir,
            type(exc).__name__,
        )
        return _ScannedDb(all_messages, all_turns, all_usage)
    for entry in entries:
        agent = _parse_agent_dir(entry.name)
        if agent is None or agent in exclude_agents:
            continue
        db = entry / "agent.db"
        mtime = _latest_mtime(db)
        if mtime is None or (cutoff_mtime is not None and mtime < cutoff_mtime):
            continue
        try:
            scanned = _read_agent_db(
                db,
                agent,
                since_utc=since_utc,
                upper_utc=upper_utc,
                timeout_s=timeout_s,
                birth_label=birth_label,
                peer=peer,
            )
        except (OSError, SQLiteError, ValueError, RuntimeError) as exc:
            if peer is not None:
                peer.unreadable += 1
            _log.warning("Skipping unreadable agent.db for %s: %s", agent, type(exc).__name__)
            continue
        all_messages.extend(scanned.messages)
        all_turns.extend(scanned.turns)
        all_usage.extend(scanned.usage)
    return _ScannedDb(all_messages, all_turns, all_usage)


def _aggregate_turns(
    all_turns: list[_TurnRow],
    effective_until: datetime,
    buckets: dict[UUID, _AgentTotals],
) -> tuple[int, int, float, list[LocalFailedTurn]]:
    turns_count = 0
    failed_count = 0
    work_seconds = 0.0
    failed_samples: list[LocalFailedTurn] = []
    for turn in all_turns:
        if turn.ended_at > effective_until:
            continue
        seconds = _turn_work_seconds(turn)
        turns_count += 1
        work_seconds += seconds
        bucket = _agent_bucket(buckets, turn.agent, turn.label)
        bucket.turns += 1
        bucket.active_work_seconds += seconds
        if turn.failure is not None:
            failed_count += 1
            bucket.failed_turns += 1
            failed_samples.append(
                LocalFailedTurn(
                    agent=turn.agent,
                    label=turn.label,
                    turn_key=turn.turn_key,
                    status=turn.failure,
                    started_at=turn.started_at,
                    ended_at=turn.ended_at,
                )
            )
    failed_samples.sort(
        key=lambda item: (item.ended_at, str(item.agent), item.turn_key), reverse=True
    )
    return turns_count, failed_count, work_seconds, failed_samples


def _aggregate_usage(
    all_usage: list[_UsageRow],
    effective_until: datetime,
    buckets: dict[UUID, _AgentTotals],
) -> tuple[int, int, int, int, int, float]:
    model_calls = 0
    tokens_in = 0
    tokens_out = 0
    tokens_reasoning = 0
    cache_read = 0
    cost_usd = 0.0
    for use in all_usage:
        if use.occurred_at > effective_until:
            continue
        model_calls += use.calls
        tokens_in += use.tokens_in
        tokens_out += use.tokens_out
        tokens_reasoning += use.tokens_reasoning
        cache_read += use.cache_read
        cost_usd += use.cost_usd
        bucket = _agent_bucket(buckets, use.agent, use.label)
        bucket.model_calls += use.calls
        bucket.tokens_in += use.tokens_in
        bucket.tokens_out += use.tokens_out
        bucket.cache_read += use.cache_read
        bucket.cost_usd += use.cost_usd
    return model_calls, tokens_in, tokens_out, tokens_reasoning, cache_read, cost_usd


def _rank_agents(buckets: dict[UUID, _AgentTotals]) -> list[LocalAgentActivity]:
    agents = [
        LocalAgentActivity(
            agent=agent,
            label=bucket.label,
            user_messages=bucket.user_messages,
            turns=bucket.turns,
            failed_turns=bucket.failed_turns,
            active_work_seconds=round(bucket.active_work_seconds, 3),
            model_calls=bucket.model_calls,
            tokens_in=bucket.tokens_in,
            tokens_out=bucket.tokens_out,
            cache_read=bucket.cache_read,
            cost_usd=round(bucket.cost_usd, 6),
        )
        for agent, bucket in buckets.items()
    ]
    agents.sort(
        key=lambda item: (
            -item.cost_usd,
            -item.failed_turns,
            -item.turns,
            -item.active_work_seconds,
            str(item.agent),
        )
    )
    return agents


def read_local_fleet_activity(
    agent_state_dir: Path,
    *,
    host_db_path: Path | None = None,
    since: datetime | None = None,
    observed_at: datetime,
    exclude_agents: frozenset[UUID] = frozenset(),
    include_messages: bool = True,
    limit_per_host: int = 5_000,
    top_agents_limit: int = 20,
    failed_turns_limit: int = 20,
    timeout_s: float = 2.0,
    birth_label: Callable[[UUID], str | None] = _no_label,
    include_peer_activity: bool = False,
    peer_exclude_agent: UUID | int | None = None,
    alias_for: Callable[[UUID], int | None] = _no_alias,
) -> LocalFleetActivityRead:
    """Read local user messages, spawns, turns, and usage in `(since, effective_until]`."""
    if limit_per_host < 1:
        raise ValueError("limit_per_host must be at least 1")
    upper_utc = observed_at.astimezone(UTC).replace(microsecond=0)
    since_utc = (
        None
        if since is None
        else (since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC))
    )
    if since_utc is not None and since_utc > upper_utc:
        return _empty_read(since_utc)

    rows, registry, registry_errors = _read_activity_registry(
        host_db_path, include_peer=include_peer_activity, timeout_s=timeout_s
    )
    peer = (
        PeerActivityScan(
            PeerWindow(since_utc, upper_utc),
            registry,
            alias_for,
            peer_exclude_agent,
            unreadable=registry_errors,
        )
        if include_peer_activity
        else None
    )
    scanned = _scan_agent_dbs(
        agent_state_dir,
        since_utc=since_utc,
        upper_utc=upper_utc,
        exclude_agents=exclude_agents,
        timeout_s=timeout_s,
        birth_label=birth_label,
        peer=peer,
    )
    scanned.messages.sort(key=lambda item: (item.received_at, str(item.agent), item.inbox_id))
    truncated = len(scanned.messages) > limit_per_host
    selected_messages = scanned.messages[:limit_per_host]
    effective_until = selected_messages[-1].received_at if truncated else upper_utc

    buckets: dict[UUID, _AgentTotals] = {}
    for msg in selected_messages:
        _agent_bucket(buckets, msg.agent, msg.label).user_messages += 1

    turns_count, failed_count, work_seconds, failed_samples = _aggregate_turns(
        scanned.turns, effective_until, buckets
    )
    model_calls, tokens_in, tokens_out, tokens_reasoning, cache_read, cost_usd = _aggregate_usage(
        scanned.usage, effective_until, buckets
    )
    spawned_agents = _count_spawned_agents(
        rows,
        since_utc=since_utc,
        until_utc=effective_until,
        exclude=exclude_agents,
    )
    return LocalFleetActivityRead(
        effective_until=effective_until,
        messages=tuple(selected_messages) if include_messages else (),
        metrics=LocalHostMetrics(
            user_messages=len(selected_messages),
            spawned_agents=spawned_agents,
            turns=turns_count,
            failed_turns=failed_count,
            active_work_seconds=round(work_seconds, 3),
            model_calls=model_calls,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_reasoning=tokens_reasoning,
            cache_read=cache_read,
            cost_usd=round(cost_usd, 6),
            messages_truncated=truncated,
        ),
        top_agents=tuple(_rank_agents(buckets)[:top_agents_limit]),
        failed_turns=tuple(failed_samples[:failed_turns_limit]),
        peer_activity=peer.finish(effective_until) if peer else None,
    )
