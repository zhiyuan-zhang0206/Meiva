"""Classify peer activity inside the existing read-only Agent DB transaction."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from sqlite3 import Connection
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.host.agents.peer_activity import (
    PEER_ACTIVITY_FACT_LIMIT,
    PEER_ACTIVITY_TAIL,
    PEER_ACTIVITY_WIRE_BYTES,
    ActivityTime,
    HarnessName,
    HostPeerActivity,
    PeerAction,
    PeerAgentFacts,
    PeerReceipt,
    PeerRole,
    PeerSend,
    PeerTurn,
    PeerTurnKind,
    PeerUsage,
    PeerUsageBreakdown,
    ReceiptKind,
)
from base.host.boundary.untyped import object_of
from mmhr.domain.inbox.peer_activity_tools import (
    PEER_TOOL_BODY_LIMIT,
    ToolEvidence,
    agent_id,
    is_probe,
    operation_digest,
    progress_candidate,
    reply_evidence,
    tool_evidence,
)

_START_SLOP = timedelta(seconds=1)
_MAX_SILENT_TURN = timedelta(seconds=4)
# The raw scan has a separate bound for local-only timeline and usage evidence.
_ROWS_PER_AGENT = 12_000
_INPUT_ROWS = TypeAdapter(list[tuple[int, str, str, str, str | None, str, str | None, int, int]])
_TURN_ROWS = TypeAdapter(
    list[tuple[str, str, str, ActivityTime | None, ActivityTime | None, str | None, str | None]]
)
type _ToolRow = tuple[
    str, str, str | None, str | None, str, str, str, str | None, bool | None, str | None
]
_TOOL_ROWS: TypeAdapter[list[_ToolRow]] = TypeAdapter(list[_ToolRow])
_USAGE_ROWS = TypeAdapter(
    list[
        tuple[
            str,
            int,
            ActivityTime,
            int,
            int,
            int,
            int,
            int | None,
            int,
            float | None,
            bool,
            str | None,
        ]
    ]
)
_FIRST_INPUT: TypeAdapter[tuple[str, str, str, ActivityTime | None] | None] = TypeAdapter(
    tuple[str, str, str, ActivityTime | None] | None
)
_REGISTRY = TypeAdapter(list[tuple[str, str | None, str | None, bool | None]])
_HARNESSES: TypeAdapter[HarnessName] = TypeAdapter(HarnessName)


def _activity_time(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    value = datetime.fromisoformat(raw)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _harness(raw: str | None) -> HarnessName | None:
    return _HARNESSES.validate_python(raw) if raw is not None else None


def _after(value: datetime, since: datetime | None) -> bool:
    return since is None or value > since


@dataclass(frozen=True, slots=True)
class PeerAgentIdentity:
    parent: UUID | None = None
    harness: HarnessName | None = None
    visible: bool | None = None


def read_peer_registry(conn: Connection) -> dict[UUID, PeerAgentIdentity]:
    raw = conn.execute(
        "SELECT agent_uuid, json_extract(entry_json, '$.parent'), "
        "json_extract(entry_json, '$.harness'), json_extract(entry_json, '$.display_to_user') "
        "FROM host_agent_registry"
    ).fetchall
    return {
        UUID(agent): PeerAgentIdentity(agent_id(parent), _harness(harness), visible)
        for agent, parent, harness, visible in _REGISTRY.validate_python(object_of(raw))
    }


@dataclass(frozen=True, slots=True)
class PeerWindow:
    since: datetime | None
    observed_at: datetime

    @property
    def lower(self) -> datetime | None:
        # A fresh batch reevaluates the previous batch's provisional receipt tail.
        return self.since - PEER_ACTIVITY_TAIL if self.since else None

    @property
    def bounds(self) -> tuple[str, str]:
        # SQL uses whole seconds as a coarse filter. Window membership uses parsed UTC clocks.
        return (
            self.lower.isoformat()[:19] if self.lower else "",
            (self.observed_at + PEER_ACTIVITY_TAIL).isoformat()[:19],
        )


@dataclass(frozen=True, slots=True)
class _Input:
    inbox_id: int
    kind: str
    at: datetime | None
    scope: ReceiptKind | None
    source: UUID | None
    key: str
    candidate: bool
    turn_key: str | None
    stopped: bool


@dataclass(slots=True)
class _Turn:
    key: str
    origin: str
    status: str
    started: datetime | None
    ended: datetime | None
    harness: HarnessName | None
    session: str | None
    inputs: list[_Input] = field(default_factory=list)
    sends: list[PeerSend] = field(default_factory=list)
    work_at: list[datetime] = field(default_factory=list)
    effective: bool = False
    substantial: bool = False
    uncertain: bool = False
    work_uncertain: bool = False
    uncertain_work_at: list[datetime] = field(default_factory=list)
    artifacts: int = 0


@dataclass(frozen=True, slots=True)
class _UsagePoint:
    at: datetime
    usage: PeerUsage
    exact_turn: str | None
    estimated_turn: str | None


@dataclass(slots=True)
class AgentPeerScan:
    agent: UUID
    identity: PeerAgentIdentity
    worker: bool
    born_at: datetime | None
    receipts: list[PeerReceipt]
    turns: list[PeerTurn]
    sends: list[PeerSend]
    usage: list[_UsagePoint]
    dropped: int


def _receipt_kind(kind: str, key: str, label: str | None, content: str) -> ReceiptKind | None:
    if kind != "peer":
        return None
    if key.startswith("birth-prompt:"):
        return "birth"
    if key.startswith(("peer-interrupt:", "ext-interrupt:")):
        return "interrupt"
    return "probe" if is_probe(key, label, content) else "message"


def _read_turns(conn: Connection, window: PeerWindow) -> dict[str, _Turn]:
    raw = conn.execute(
        """
        SELECT turn_key, origin, status, started_at, ended_at,
            json_extract(result_json, '$.harness'), json_extract(result_json, '$.session_id')
        FROM host_projected_turns
        WHERE COALESCE(ended_at, started_at) >= ? AND COALESCE(started_at, ended_at) <= ? || 'Z'
        ORDER BY COALESCE(ended_at, started_at), turn_key
        LIMIT ?
        """,
        (*window.bounds, _ROWS_PER_AGENT + 1),
    ).fetchall
    return {
        key: _Turn(key, origin, status, started, ended, _harness(harness), session)
        for key, origin, status, started, ended, harness, session in _TURN_ROWS.validate_python(
            object_of(raw)
        )
    }


def _read_inputs(
    conn: Connection, label: str | None, window: PeerWindow, turns: dict[str, _Turn]
) -> list[_Input]:
    lower, upper = window.bounds
    raw = conn.execute(
        """
        SELECT i.id, i.kind, i.principal, i.operation_key, i.received_at,
            CASE WHEN i.kind = 'peer' THEN substr(i.content, 1, 4096) ELSE '' END,
            l.turn_key, COALESCE(l.ordinal, 0), s.inbox_id IS NOT NULL
        FROM host_inbox i
        LEFT JOIN host_projected_turn_inputs l ON l.inbox_id = i.id
        LEFT JOIN host_projected_turns t ON t.turn_key = l.turn_key
        LEFT JOIN host_stopped_input s ON s.inbox_id = i.id
        WHERE (i.kind = 'peer' AND i.received_at BETWEEN ? AND ? || 'Z')
            OR (COALESCE(t.ended_at, t.started_at) >= ?
                AND COALESCE(t.started_at, t.ended_at) <= ? || 'Z')
        ORDER BY l.ordinal, i.id
        LIMIT ?
        """,
        (lower, upper, lower, upper, _ROWS_PER_AGENT + 1),
    ).fetchall
    inputs: list[_Input] = []
    for (
        inbox,
        kind,
        principal,
        key,
        when,
        body,
        turn_key,
        _,
        stopped,
    ) in _INPUT_ROWS.validate_python(object_of(raw)):
        scope = _receipt_kind(kind, key, label, body)
        source = (
            agent_id(principal.removeprefix("agent:")) if principal.startswith("agent:") else None
        )
        item = _Input(
            inbox,
            kind,
            _activity_time(when),
            scope,
            source,
            operation_digest(key),
            scope == "message" and progress_candidate(body) == "progress",
            turn_key,
            bool(stopped),
        )
        if turn_key in turns:
            turns[turn_key].inputs.append(item)
        inputs.append(item)
    return inputs


def _is_user_input(item: _Input) -> bool:
    return item.kind in {"user", "question_answer"}


def _startup_batch(turn: _Turn) -> list[_Input] | None:
    start = turn.started
    first = turn.inputs[0].at
    if start is None or first is None or first >= start + _START_SLOP:
        return None
    return [item for item in turn.inputs if item.at is not None and item.at < start + _START_SLOP]


def _cohort(turn: _Turn) -> PeerTurnKind:
    if not any(item.scope for item in turn.inputs):
        return "no_peer"
    if turn.origin != "input":
        return "appended"
    initial = _startup_batch(turn)
    if initial is None:
        return "unknown_start"
    scopes = {item.scope for item in initial} - {None}
    if not scopes:
        return "appended"
    if any(map(_is_user_input, initial)):
        return "user_at_start"
    if any(map(_is_user_input, turn.inputs)):
        return "user_steer"
    for kind in ("birth", "interrupt", "probe"):
        if kind in scopes:
            return kind
    return "pure_peer" if all(item.scope == "message" for item in turn.inputs) else "other_mixed"


def _scan_timeline_rows(conn: Connection, window: PeerWindow, turns: dict[str, _Turn]) -> int:
    raw = conn.execute(
        """
        SELECT i.turn_id, i.kind, i.source, COALESCE(i.started_at, i.created_at), substr(i.payload, 1, ?),
            i.meta_json, CASE WHEN length(i.payload) > ? THEN 'truncated' ELSE i.body_state END,
            o.status, json_extract(o.meta_json, '$.tool_is_error'),
            COALESCE(o.ended_at, o.created_at, i.ended_at)
        FROM host_projected_turns t
        JOIN timeline_items i ON i.turn_id = t.turn_key
        LEFT JOIN timeline_items o ON o.seq = (
            SELECT seq FROM timeline_items
            WHERE parent_item_id = i.item_id AND kind = 'tool_call_output' ORDER BY seq DESC LIMIT 1
        )
        WHERE i.kind IN ('assistant_message', 'tool_call')
          AND COALESCE(t.ended_at, t.started_at) >= ?
          AND COALESCE(t.started_at, t.ended_at) <= ? || 'Z'
        ORDER BY i.seq
        LIMIT ?
        """,
        (PEER_TOOL_BODY_LIMIT, PEER_TOOL_BODY_LIMIT, *window.bounds, _ROWS_PER_AGENT + 1),
    )
    total = 0
    while batch := _TOOL_ROWS.validate_python(object_of(raw.fetchmany, 128)):
        total += len(batch)
        _observe_timeline(batch, turns)
    return total


def _observe_timeline(
    rows: list[_ToolRow],
    turns: dict[str, _Turn],
) -> None:
    for key, kind, source, at, payload, meta, body, result, error, ended in rows:
        if key not in turns:
            continue
        turn = turns[key]
        turn.artifacts += 1
        if kind == "assistant_message":
            reply = reply_evidence(payload, meta, source)
            turn.effective |= reply.visible
            turn.substantial |= reply.substantive
            if reply.unavailable or body != "available":
                turn.uncertain = True
                _record_uncertain_work(turn, _activity_time(at))
            continue
        tool = tool_evidence(source, payload, available=body == "available")
        _observe_tool(
            turn,
            tool,
            _activity_time(at),
            _activity_time(ended),
            success=result == "completed" and not error,
        )


def _observe_tool(
    turn: _Turn,
    tool: ToolEvidence,
    started: datetime | None,
    ended: datetime | None,
    *,
    success: bool,
) -> None:
    turn.sends.extend(
        PeerSend(
            turn_key=turn.key,
            sent_at=started,
            ended_at=ended,
            operation=send.operation,
            recipient=send.recipient,
        )
        for send in tool.sends
    )
    if tool.kind == "routine":
        return
    if tool.kind == "send":
        turn.effective |= success
        turn.uncertain |= not success
        return
    if not success or tool.kind == "unknown":
        turn.uncertain = True
        _record_uncertain_work(turn, started)
        return
    turn.effective |= tool.kind == "effect"
    turn.substantial |= tool.kind in {"verification", "other"}
    if started is not None and tool.kind in {"effect", "verification"}:
        turn.work_at.append(started)
    else:
        _record_uncertain_work(turn, started)


def _record_uncertain_work(turn: _Turn, started: datetime | None) -> None:
    if started is None:
        turn.work_uncertain = True
    else:
        turn.uncertain_work_at.append(started)


def _action(turn: _Turn) -> PeerAction:
    if turn.effective:
        return "effective"
    if turn.uncertain or turn.status != "completed" or turn.ended is None:
        return "uncertain"
    if (
        not turn.artifacts
        and turn.started is not None
        and turn.ended - turn.started > _MAX_SILENT_TURN
    ):
        return "uncertain"
    return "substantive" if turn.substantial else "idle"


def _followup(turn: _Turn, next_turns: list[_Turn], after: int) -> tuple[datetime | None, bool]:
    if turn.ended is None or turn.session is None:
        return None, False
    complete = True
    for index in range(after, len(next_turns)):
        other = next_turns[index]
        if other.started is None or other.started < turn.ended:
            continue
        if other.started > turn.ended + PEER_ACTIVITY_TAIL:
            break
        if other.inputs or other.origin == "input":
            break
        if other.session == turn.session:
            if other.work_at:
                return min(other.work_at), complete
            complete &= _has_complete_work_trace(other) and not other.uncertain_work_at
    return None, complete


def _has_complete_work_trace(turn: _Turn) -> bool:
    return (
        turn.status == "completed"
        and turn.started is not None
        and turn.ended is not None
        and (turn.artifacts > 0 or turn.ended - turn.started <= _MAX_SILENT_TURN)
        and not turn.work_uncertain
    )


def _project_turn(
    turn: _Turn, followup: tuple[datetime | None, bool], observed_at: datetime
) -> PeerTurn | None:
    end = turn.ended or turn.started
    if end is None:
        return None
    sources = sorted({item.source for item in turn.inputs if item.source is not None})
    return PeerTurn(
        turn_key=turn.key,
        started_at=turn.started,
        ended_at=end,
        kind=_cohort(turn),
        harness=turn.harness,
        action="uncertain" if len(sources) > 32 else _action(turn),
        sources=tuple(sources[:32]),
        last_work_at=max((at for at in turn.work_at if at <= observed_at), default=None),
        followup_work_at=followup[0],
        work_observed=_has_complete_work_trace(turn) and followup[1],
        last_uncertain_work_at=max(
            (at for at in turn.uncertain_work_at if at <= observed_at), default=None
        ),
    )


def _estimate_usage_turn(
    call: str, at: datetime, sessions: dict[tuple[str, str], list[_Turn]]
) -> str | None:
    prefix, _, tail = call.partition(":")
    session, _, _ = tail.partition(":")
    harness = {"agy": "antigravity", "claude": "claude_code", "codex": "codex"}.get(prefix)
    if harness is None or not session:
        return None
    matches = [
        turn.key
        for turn in sessions.get((harness, session), ())
        if turn.started is not None and turn.ended is not None and turn.started <= at <= turn.ended
    ]
    return matches[0] if len(matches) == 1 else None


def _read_usage(conn: Connection, window: PeerWindow, turns: Iterable[_Turn]) -> list[_UsagePoint]:
    lower = window.since.isoformat()[:19] if window.since else ""
    raw = conn.execute(
        """
        SELECT u.call_id, u.turn_inbox_id, u.occurred_at, u.calls, u.tokens_in, u.tokens_out,
            u.tokens_reasoning, u.cache_read, u.cache_write_5m + u.cache_write_30m + u.cache_write_1h,
            u.cost_usd, u.priced, l.turn_key
        FROM host_llm_usage_ledger u
        LEFT JOIN host_projected_turn_inputs l ON l.inbox_id = u.turn_inbox_id
        WHERE u.occurred_at BETWEEN ? AND ? || 'Z'
        ORDER BY u.occurred_at, u.call_id LIMIT ?
        """,
        (lower, window.bounds[1], _ROWS_PER_AGENT + 1),
    ).fetchall
    sessions: dict[tuple[str, str], list[_Turn]] = defaultdict(list)
    for turn in turns:
        if turn.session is not None and turn.harness is not None:
            sessions[(turn.harness, turn.session)].append(turn)
    points: list[_UsagePoint] = []
    for (
        call,
        inbox,
        at,
        calls,
        tin,
        tout,
        reasoning,
        cr,
        cw,
        cost,
        priced,
        exact,
    ) in _USAGE_ROWS.validate_python(object_of(raw)):
        if not _after(at, window.since) or at > window.observed_at:
            continue
        points.append(
            _UsagePoint(
                at,
                PeerUsage(
                    rows=1,
                    calls=calls,
                    priced=int(priced),
                    tokens_in=tin,
                    tokens_out=tout,
                    reasoning=reasoning,
                    cache_read=cr or 0,
                    cache_write=cw,
                    cost_usd=cost or 0,
                ),
                exact,
                _estimate_usage_turn(call, at, sessions) if inbox == 0 else None,
            )
        )
    return points


def _receipt(item: _Input, when: datetime, scope: ReceiptKind) -> PeerReceipt:
    link = "linked" if item.turn_key else "stopped" if item.stopped else "unlinked"
    return PeerReceipt(
        inbox_id=item.inbox_id,
        source=item.source,
        received_at=when,
        kind=scope,
        candidate="progress" if item.candidate else "audit_required",
        turn_key=item.turn_key,
        operation=item.key,
        link=link,
    )


def scan_peer_agent(
    conn: Connection,
    agent: UUID,
    label: str | None,
    identity: PeerAgentIdentity,
    window: PeerWindow,
    excludes: Callable[[UUID | None], bool],
) -> AgentPeerScan:
    turns = _read_turns(conn, window)
    inputs = _read_inputs(conn, label, window, turns)
    worker, born_at = _first_peer_task(conn, identity)
    timeline_rows = _scan_timeline_rows(conn, window, turns) if turns else 0
    usage = _read_usage(conn, window, turns.values())
    saturated = sum(len(rows) > _ROWS_PER_AGENT for rows in (turns, inputs, usage))
    if timeline_rows > _ROWS_PER_AGENT or len(inputs) > _ROWS_PER_AGENT:
        for turn in turns.values():
            turn.uncertain = True
            turn.work_uncertain = True
        saturated += int(timeline_rows > _ROWS_PER_AGENT)
    return AgentPeerScan(
        agent=agent,
        identity=identity,
        worker=worker,
        born_at=born_at,
        receipts=_project_receipts(inputs, window, excludes),
        turns=_project_turns(turns.values(), window.observed_at, excludes),
        sends=[send for turn in turns.values() for send in turn.sends],
        usage=usage,
        dropped=saturated,
    )


def _first_peer_task(conn: Connection, identity: PeerAgentIdentity) -> tuple[bool, datetime | None]:
    first = _FIRST_INPUT.validate_python(
        object_of(
            conn.execute(
                "SELECT kind, principal, operation_key, received_at FROM host_inbox ORDER BY id LIMIT 1"
            ).fetchone
        )
    )
    born_at = first[3] if first and first[2].startswith("birth-prompt:") else None
    worker = bool(
        identity.visible is False
        and identity.parent
        and first
        and first[0] == "peer"
        and (born_at is not None or first[1] == f"agent:{identity.parent}")
    )
    return worker, born_at


def _project_receipts(
    inputs: Iterable[_Input], window: PeerWindow, excludes: Callable[[UUID | None], bool]
) -> list[PeerReceipt]:
    return [
        _receipt(item, item.at, item.scope)
        for item in inputs
        if item.scope is not None
        and item.at is not None
        and not excludes(item.source)
        and _after(item.at, window.lower)
        and item.at <= window.observed_at
    ]


def _project_turns(
    turns: Iterable[_Turn], observed_at: datetime, excludes: Callable[[UUID | None], bool]
) -> list[PeerTurn]:
    ordered = sorted(turns, key=lambda turn: turn.started or observed_at)
    result: list[PeerTurn] = []
    for index, turn in enumerate(ordered):
        if any(excludes(item.source) for item in turn.inputs):
            continue
        followup = _followup(turn, ordered, index + 1)
        fact = _project_turn(turn, followup, observed_at)
        if fact is not None:
            result.append(fact)
    return result


@dataclass(slots=True)
class _UsageSum:
    rows: int = 0
    calls: int = 0
    priced: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    reasoning: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: float = 0.0

    def add(self, usage: PeerUsage) -> None:
        self.rows += usage.rows
        self.calls += usage.calls
        self.priced += usage.priced
        self.tokens_in += usage.tokens_in
        self.tokens_out += usage.tokens_out
        self.reasoning += usage.reasoning
        self.cache_read += usage.cache_read
        self.cache_write += usage.cache_write
        self.cost_usd += usage.cost_usd

    def result(self) -> PeerUsage:
        return PeerUsage(
            rows=self.rows,
            calls=self.calls,
            priced=self.priced,
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
            reasoning=self.reasoning,
            cache_read=self.cache_read,
            cache_write=self.cache_write,
            cost_usd=round(self.cost_usd, 6),
        )


def _usage_breakdown(
    points: Iterable[_UsagePoint], idle: set[str], until: datetime
) -> PeerUsageBreakdown:
    total, exact, estimated, idle_exact, idle_estimated = (_UsageSum() for _ in range(5))
    paired: set[str] = set()
    for point in points:
        if point.at > until:
            continue
        total.add(point.usage)
        if point.exact_turn is not None:
            exact.add(point.usage)
            if point.exact_turn in idle:
                idle_exact.add(point.usage)
                paired.add(point.exact_turn)
        elif point.estimated_turn is not None:
            estimated.add(point.usage)
            if point.estimated_turn in idle:
                idle_estimated.add(point.usage)
                paired.add(point.estimated_turn)
    return PeerUsageBreakdown(
        total=total.result(),
        exact=exact.result(),
        estimated=estimated.result(),
        idle_exact=idle_exact.result(),
        idle_estimated=idle_estimated.result(),
        idle_turns_with_usage=len(paired),
    )


def _window_receipts(
    receipts: Iterable[PeerReceipt], until: datetime, window_turns: set[str]
) -> tuple[PeerReceipt, ...]:
    return tuple(
        item.model_copy(update={"link": "outside_window"})
        if item.link == "linked" and item.turn_key not in window_turns
        else item
        for item in receipts
        if item.received_at <= until
    )


def _agent_role(scan: AgentPeerScan) -> PeerRole:
    if scan.identity.visible:
        return "visible"
    if scan.identity.visible is None:
        return "unknown"
    return "worker" if scan.worker else "other"


def _is_idle_in_window(turn: PeerTurn, window_turns: set[str]) -> bool:
    return turn.turn_key in window_turns and turn.kind == "pure_peer" and turn.action == "idle"


def finalize_peer_agent(
    scan: AgentPeerScan,
    window: PeerWindow,
    until: datetime,
    alias_for: Callable[[UUID], int | None],
) -> PeerAgentFacts:
    turns = tuple(
        turn
        for turn in scan.turns
        if turn.started_at is None or turn.started_at <= until + PEER_ACTIVITY_TAIL
    )
    window_turns = {
        turn.turn_key
        for turn in turns
        if _after(turn.ended_at, window.since) and turn.ended_at <= until
    }
    idle = {turn.turn_key for turn in turns if _is_idle_in_window(turn, window_turns)}
    born = scan.born_at if scan.born_at is not None and scan.born_at <= until else None
    identity = scan.identity
    keys = {turn.turn_key for turn in turns}
    return PeerAgentFacts(
        agent=scan.agent,
        parent=identity.parent,
        harness=identity.harness,
        alias=alias_for(scan.agent),
        role=_agent_role(scan),
        born_at=born,
        receipts=_window_receipts(scan.receipts, until, window_turns),
        turns=turns,
        sends=tuple(send for send in scan.sends if send.turn_key in keys),
        usage=_usage_breakdown(scan.usage, idle, until),
    )


@dataclass(slots=True)
class PeerActivityScan:
    window: PeerWindow
    registry: dict[UUID, PeerAgentIdentity]
    alias_for: Callable[[UUID], int | None]
    exclude: UUID | int | None
    agents: list[AgentPeerScan] = field(default_factory=list)
    dropped: int = 0
    unreadable: int = 0
    count: int = 0
    usage_rows: int = 0

    def _excluded(self, agent: UUID | None) -> bool:
        if agent is None:
            return False
        if isinstance(self.exclude, int):
            return self.alias_for(agent) == self.exclude
        return agent == self.exclude

    def read(self, conn: Connection, agent: UUID, label: str | None) -> None:
        if self._excluded(agent):
            return
        identity = self.registry.get(agent, PeerAgentIdentity())
        scan = scan_peer_agent(conn, agent, label, identity, self.window, self._excluded)
        count = len(scan.receipts) + len(scan.turns) + len(scan.sends) + 1
        if count == 1 and not scan.usage:
            return
        if (
            self.count + count > PEER_ACTIVITY_FACT_LIMIT
            or self.usage_rows + len(scan.usage) > 100_000
        ):
            # Preserve whole agents and surface the omitted fact count. A partial sender trace
            # could incorrectly make an unmatched delivery look like a completed handoff.
            self.dropped += count
            return
        self.count += count
        self.usage_rows += len(scan.usage)
        self.dropped += scan.dropped
        self.agents.append(scan)

    def finish(self, until: datetime) -> HostPeerActivity:
        agents: list[PeerAgentFacts] = []
        size = 0
        dropped = self.dropped
        for scan in self.agents:
            facts = finalize_peer_agent(scan, self.window, until, self.alias_for)
            size += len(facts.model_dump_json().encode()) + 1
            if size > PEER_ACTIVITY_WIRE_BYTES:
                dropped += len(facts.turns) + len(facts.receipts) + len(facts.sends) + 1
            else:
                agents.append(facts)
        return HostPeerActivity(
            since=self.window.since,
            until=until,
            observed_at=self.window.observed_at,
            agents=tuple(agents),
            dropped_facts=dropped,
            unreadable_databases=self.unreadable,
        )
