"""Read live Chat timeline rows, last replies and read turns from the turn projection.

The stored per-agent sequence (`agent_timeline_row`) orders inbox rows and CLI-origin turns; each
inbox row reads its settled turn, status, publication and record work through the projected-turn
store and its record/checkpoint evidence reader. Rows that have no projected turn yet (queued,
running, or an unprojected host failure) read the live claim store until the delivery service takes
that over.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.sqlite_store import (
    HostInboundFact,
    read_inbound_fact,
    read_inbound_received_times,
)
from base.agents.incarnation.prior_messages import read_latest_prior_reply
from base.agents.to_user.delivery.sqlite_store import publication_by_id
from base.agents.to_user.delivery.timeline_row import TimelineRow, publication_timeline_seq
from base.api_contracts.runtime_event import MAX_SEQ
from base.clock import utc_now
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordCache,
    ExternalRecordReader,
    ExternalRecordSource,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_turn_facts import (
    read_timeline_rows,
    read_turn_timings,
)
from services.agent_runner.agent_host.invocation.host_turn_projection import (
    ProjectedTurnEvidence,
    ProjectedTurnQuery,
    read_projected_input_timestamp,
    read_projected_reply,
    read_projected_work,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    read_turn,
    read_work_steps,
    reply_publication_timestamp,
    steered_foreground,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
    ProjectedTurn,
    ProjectedTurnResult,
    ProjectedTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.settlement.cli_turns import (
    CliTurn,
    read_cli_turn,
)
from services.agent_runner.agent_host.invocation.settlement.delivery_evidence import (
    meiva_reply,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    projected_reply_created_at,
    read_projected_turn_for_inbox,
    read_projected_turn_for_publication,
    read_projected_turn_inputs,
    read_projected_work_steps,
)

type ProjectionEvidenceFactory = Callable[[UUID, Connection], ProjectedTurnEvidence | None]
type CliReplyResolver = Callable[[UUID, HostTurnResult], Awaitable[str]]
type ProjectionSourceResolver = Callable[[UUID, str], ExternalRecordSource | None]


class LatestReplyReader(Protocol):
    async def __call__(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None: ...


class LiveReplyReader(Protocol):
    async def __call__(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None: ...


def _no_evidence(_agent: UUID, _conn: Connection) -> ProjectedTurnEvidence | None:
    return None


@dataclass(slots=True)
class HostProjectionEvidence:
    """Record evidence reader for one Agent's projected external turns.

    Sources are resolved per turn harness, so a projected turn from a harness the Agent has
    since switched away from still reads its own record. Parsed record contexts are shared
    through `cache` across the evidence instances a render creates for its rows.
    """

    conn: Connection
    source: Callable[[str], ExternalRecordSource | None]
    cache: ExternalRecordCache | None = None
    _readers: dict[str, ExternalRecordReader | None] = field(
        default_factory=dict[str, ExternalRecordReader | None], init=False
    )

    def _record_reader(self, harness: str) -> ExternalRecordReader | None:
        if harness in self._readers:
            return self._readers[harness]
        source = self.source(harness)
        if source is None:
            self._readers[harness] = None
            return None
        reader = ExternalRecordReader(self.conn, {harness: source}, cache=self.cache)
        self._readers[harness] = reader
        return reader

    def read_reply(self, query: ProjectedTurnQuery) -> str | None:
        reader = self._record_reader(query.turn.result.harness)
        return None if reader is None else reader.read_reply(query)

    def read_work(
        self, query: ProjectedTurnQuery
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        reader = self._record_reader(query.turn.result.harness)
        return None if reader is None else reader.read_work(query)

    def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
        reader = self._record_reader(query.turn.result.harness)
        return None if reader is None else reader.read_input_timestamp(query)


def record_evidence_factory(
    sources: ProjectionSourceResolver,
    *,
    cache: ExternalRecordCache | None = None,
) -> ProjectionEvidenceFactory:
    shared = ExternalRecordCache() if cache is None else cache

    def factory(agent: UUID, conn: Connection) -> ProjectedTurnEvidence:
        return HostProjectionEvidence(conn, lambda harness: sources(agent, harness), shared)

    return factory


@dataclass(frozen=True, slots=True)
class ProjectedTimelineEntry:
    """One inbox row of the live Chat timeline, its turn and its projection metadata."""

    fact: HostInboundFact
    projected: ProjectedTurn | None
    live: HostTurnRecord | None
    work_steps: tuple[TimelineItem, ...]
    may_replay_work: bool
    received_at: str | None = None
    reply_created_at: str | None = None
    timing: tuple[str, str | None] | None = None
    foreground_inbox_id: int | None = None
    timeline_seq: int = 0
    publication_seq: int | None = None

    @property
    def turn(self) -> ProjectedTurn | HostTurnRecord | None:
        return self.projected if self.projected is not None else self.live

    @property
    def publication_id(self) -> int | None:
        if self.projected is not None:
            return self.projected.publication_id
        return None if self.live is None else self.live.publication_id


@dataclass(frozen=True, slots=True)
class ResolvedTurnEvidence:
    reply: str | None
    reply_unavailable: bool
    work: tuple[str | None, tuple[TimelineItem, ...]] | None
    input_timestamp: str | None


def _published_seq(conn: Connection, publication_id: int | None) -> int | None:
    if publication_id is None:
        return None
    seq = publication_timeline_seq(conn, publication_id)
    if seq is None:
        raise ValueError("Timeline reply publication has no stored sequence")
    return seq


def entry_status_value(projected: ProjectedTurn | None, live: HostTurnRecord | None) -> str:
    if projected is not None:
        return projected.status.value
    if live is not None:
        return live.status.value
    return "received"


def wire_turn_status(
    projected: ProjectedTurn | None, live: HostTurnRecord | None
) -> tuple[str, str | None, str | None]:
    if projected is not None:
        detail = projected.failure_detail
        if projected.status is ProjectedTurnStatus.COMPLETED:
            return "completed", None, detail
        if projected.status is ProjectedTurnStatus.INTERRUPTED:
            return "failed", "interrupted", detail
        reason = None if projected.failure_reason is None else projected.failure_reason.value
        return "failed", reason, detail
    if live is not None:
        return (
            live.status.value,
            None if live.failure_reason is None else live.failure_reason.value,
            live.failure_detail,
        )
    return "received", None, None


def projected_turn_result(
    projected: ProjectedTurn | None, live: HostTurnRecord | None
) -> dict[str, object] | None:
    if projected is not None:
        return projected.result.model_dump(mode="json")
    if live is not None and live.result is not None:
        return live.result.model_dump(mode="json")
    return None


def _validated_live_record(conn: Connection, fact: HostInboundFact) -> HostTurnRecord | None:
    live = read_turn(conn, fact.receipt.inbox_id) if has_turn_schema(conn) else None
    if live is not None and not live.matches(fact.receipt):
        raise ValueError("host turn no longer matches its accepted inbox receipt")
    return live


def _live_entry_fields(
    conn: Connection,
    fact: HostInboundFact,
    live: HostTurnRecord | None,
    *,
    may_replay_work: bool,
    hide_reserved_steering: bool,
) -> tuple[
    HostTurnRecord | None,
    tuple[TimelineItem, ...],
    tuple[str, str | None] | None,
    int | None,
    str | None,
    int | None,
    bool,
]:
    inbox_id = fact.receipt.inbox_id
    if live is None:
        return None, (), None, None, None, None, False
    steering = steered_foreground(conn, inbox_id)
    if (
        hide_reserved_steering
        and live.status is HostTurnStatus.RUNNING
        and steering is not None
        and not steering[1]
    ):
        return None, (), None, None, None, None, False
    work = read_work_steps(conn, (inbox_id,)).get(inbox_id, ())
    timing = read_turn_timings(conn, (inbox_id,)).get(inbox_id)
    publication_id = live.publication_id
    return (
        live,
        work,
        timing,
        publication_id,
        reply_publication_timestamp(conn, live),
        None if steering is None else steering[0],
        may_replay_work and live.status is HostTurnStatus.COMPLETED,
    )


def _projected_entry(
    conn: Connection,
    agent: UUID,
    fact: HostInboundFact,
    row: object,
    *,
    may_replay_work: bool,
    hide_reserved_steering: bool = True,
    running: Callable[[UUID], frozenset[int]] | None = None,
    running_work: Callable[[UUID], Mapping[int, tuple[TimelineItem, ...]]] | None = None,
    running_timing: Callable[[UUID], Mapping[int, tuple[str, str | None]]] | None = None,
) -> ProjectedTimelineEntry:
    inbox_id = fact.receipt.inbox_id
    projected = read_projected_turn_for_inbox(conn, inbox_id)
    live_record = _validated_live_record(conn, fact)
    if projected is not None:
        live = None
        work = read_projected_work_steps(conn, (projected.turn_key,)).get(projected.turn_key, ())
        timing = (
            None if projected.started_at is None else (projected.started_at, projected.ended_at)
        )
        publication_id = projected.publication_id
        reply_created_at = projected_reply_created_at(conn, projected)
        inputs = read_projected_turn_inputs(conn, projected.turn_key)
        foreground = inputs[0] if len(inputs) > 1 and inputs[0] != inbox_id else None
        replay = may_replay_work and projected.status is ProjectedTurnStatus.COMPLETED
    else:
        live, work, timing, publication_id, reply_created_at, foreground, replay = (
            _live_entry_fields(
                conn,
                fact,
                live_record,
                may_replay_work=may_replay_work,
                hide_reserved_steering=hide_reserved_steering,
            )
        )
        if live is None and running is not None and inbox_id in running(agent):
            live = HostTurnRecord(
                inbox_id,
                fact.receipt.inbox_operation_id,
                fact.receipt.digest,
                HostTurnStatus.RUNNING,
            )
            if running_work is not None:
                work = running_work(agent).get(inbox_id, ())
            if running_timing is not None:
                timing = running_timing(agent).get(inbox_id)
    received = read_inbound_received_times(conn, (inbox_id,)).get(inbox_id)
    seq = getattr(row, "seq", None)
    if type(seq) is not int:
        raise ValueError("Timeline inbox row has no stored sequence")
    return ProjectedTimelineEntry(
        fact,
        projected,
        live,
        work,
        replay,
        received,
        reply_created_at,
        timing,
        foreground,
        seq,
        _published_seq(conn, publication_id),
    )


def _row_candidate(
    conn: Connection,
    agent: UUID,
    row: TimelineRow,
    *,
    may_replay_work: bool,
    running: Callable[[UUID], frozenset[int]] | None = None,
    running_work: Callable[[UUID], Mapping[int, tuple[TimelineItem, ...]]] | None = None,
    running_timing: Callable[[UUID], Mapping[int, tuple[str, str | None]]] | None = None,
) -> ProjectedTimelineEntry | CliTurn | None:
    if row.kind == "inbox":
        if row.inbox_id is None:
            raise ValueError("Malformed timeline inbox candidate")
        fact = read_inbound_fact(conn, agent, row.inbox_id)
        if fact is None:
            raise ValueError("Timeline inbox candidate disappeared in its snapshot")
        return _projected_entry(
            conn,
            agent,
            fact,
            row,
            may_replay_work=may_replay_work,
            running=running,
            running_work=running_work,
            running_timing=running_timing,
        )
    if row.publication_id is None:
        raise ValueError("Malformed timeline CLI turn candidate")
    return read_cli_turn(conn, row.publication_id, timeline_seq=row.seq)


def _foreground_carriers(
    candidates: tuple[ProjectedTimelineEntry | CliTurn, ...],
) -> dict[int, int]:
    page_ids = {
        item.fact.receipt.inbox_id
        for item in candidates
        if isinstance(item, ProjectedTimelineEntry)
    }
    carriers: dict[int, int] = {}
    for item in candidates:
        if not isinstance(item, ProjectedTimelineEntry):
            continue
        foreground = item.foreground_inbox_id
        if foreground is None or foreground in page_ids:
            continue
        inbox_id = item.fact.receipt.inbox_id
        if foreground not in carriers or inbox_id < carriers[foreground]:
            carriers[foreground] = inbox_id
    return carriers


def _with_foreground_work(
    conn: Connection,
    candidates: tuple[ProjectedTimelineEntry | CliTurn, ...],
) -> tuple[ProjectedTimelineEntry | CliTurn, ...]:
    carriers = _foreground_carriers(candidates)
    if not carriers:
        return candidates
    steps = read_work_steps(conn, tuple(carriers))
    result: list[ProjectedTimelineEntry | CliTurn] = []
    for item in candidates:
        if (
            isinstance(item, ProjectedTimelineEntry)
            and not item.work_steps
            and item.foreground_inbox_id is not None
            and carriers.get(item.foreground_inbox_id) == item.fact.receipt.inbox_id
        ):
            result.append(replace(item, work_steps=steps.get(item.foreground_inbox_id, ())))
        else:
            result.append(item)
    return tuple(result)


def read_timeline_entries(
    conn: Connection,
    agent: UUID,
    *,
    cursor: int | None,
    descending: bool,
    limit: int,
    may_replay_work: bool,
    include_cli: bool = True,
    running: Callable[[UUID], frozenset[int]] | None = None,
    running_work: Callable[[UUID], Mapping[int, tuple[TimelineItem, ...]]] | None = None,
    running_timing: Callable[[UUID], Mapping[int, tuple[str, str | None]]] | None = None,
) -> tuple[ProjectedTimelineEntry | CliTurn, ...]:
    """Read inbox and CLI-turn candidates for one page in stored sequence order."""
    if type(limit) is not int or not 0 < limit <= MAX_SEQ:
        raise ValueError("invalid timeline page size")
    rows = read_timeline_rows(
        conn,
        cursor=cursor,
        descending=descending,
        limit=limit,
        include_cli=include_cli,
    )
    candidates: list[ProjectedTimelineEntry | CliTurn] = []
    for row in rows:
        candidate = _row_candidate(
            conn,
            agent,
            row,
            may_replay_work=may_replay_work,
            running=running,
            running_work=running_work,
            running_timing=running_timing,
        )
        if candidate is not None:
            candidates.append(candidate)
    return _with_foreground_work(conn, tuple(candidates))


@dataclass(frozen=True, slots=True)
class ProjectionReader:
    """The projection-backed reader the host runtime serves timeline and last-message reads."""

    writes: HostLocalWrites
    evidence: ProjectionEvidenceFactory = _no_evidence
    cli_reply: CliReplyResolver | None = None
    live_reply: LiveReplyReader | None = None
    now: Callable[[], datetime] = field(default=utc_now)
    running_inboxes: Callable[[UUID], frozenset[int]] | None = None
    running_work: Callable[[UUID], Mapping[int, tuple[TimelineItem, ...]]] | None = None
    meiva_database: Callable[[UUID], Path | None] | None = None
    running_timing: Callable[[UUID], Mapping[int, tuple[str, str | None]]] | None = None

    def read_candidates(
        self,
        agent: UUID,
        *,
        cursor: int | None,
        descending: bool,
        limit: int,
        authorize: HostScopeCheck | None,
        replay_work: bool,
        lookahead: bool = False,
        include_cli: bool = True,
    ) -> tuple[ProjectedTimelineEntry | CliTurn, ...]:
        if type(limit) is not int or not 0 < limit <= 64:
            raise ValueError("invalid timeline page size")
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            return read_timeline_entries(
                conn,
                agent,
                cursor=cursor,
                descending=descending,
                limit=limit + (1 if lookahead else 0),
                may_replay_work=replay_work,
                include_cli=include_cli,
                running=self.running_inboxes,
                running_work=self.running_work,
                running_timing=self.running_timing,
            )

    def read_projected_entry(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None
    ) -> ProjectedTimelineEntry | None:
        if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
            raise ValueError("invalid numeric inbox cursor")
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            projected = read_projected_turn_for_inbox(conn, inbox_id)
            if projected is None:
                running = self.running_inboxes is not None and inbox_id in self.running_inboxes(
                    agent
                )
                if not running and (not has_turn_schema(conn) or read_turn(conn, inbox_id) is None):
                    return None
            fact = read_inbound_fact(conn, agent, inbox_id)
            if fact is None:
                return None
            match object_of(
                conn.execute(
                    "SELECT seq FROM agent_timeline_row WHERE inbox_id = ?", (inbox_id,)
                ).fetchone
            ):
                case (int() as seq,):
                    row: object = _SeqRow(seq)
                case _:
                    raise ValueError("Timeline inbox row has no stored sequence")
            return _projected_entry(
                conn,
                agent,
                fact,
                row,
                may_replay_work=False,
                hide_reserved_steering=False,
                running=self.running_inboxes,
                running_work=self.running_work,
                running_timing=self.running_timing,
            )

    async def resolve_turn(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        authorize: HostScopeCheck | None,
        replay_work: bool,
        need_reply: bool,
        need_timestamp: bool,
    ) -> ResolvedTurnEvidence:
        resolved = await asyncio.to_thread(
            self._resolve_turn,
            agent,
            inbox_id,
            authorize,
            replay_work=replay_work,
            need_reply=need_reply,
            need_timestamp=need_timestamp,
        )
        if isinstance(resolved, ResolvedTurnEvidence):
            return resolved
        return await self._live_turn_evidence(agent, resolved, authorize=authorize)

    def _resolve_turn(
        self,
        agent: UUID,
        inbox_id: int,
        authorize: HostScopeCheck | None,
        *,
        replay_work: bool,
        need_reply: bool,
        need_timestamp: bool,
    ) -> ResolvedTurnEvidence | _LiveTurnSnapshot:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            turn = read_projected_turn_for_inbox(conn, inbox_id)
            fact = read_inbound_fact(conn, agent, inbox_id)
            live = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
            if live is not None and (fact is None or not live.matches(fact.receipt)):
                raise ValueError("host turn no longer matches its accepted inbox receipt")
            if turn is not None:
                return self._turn_evidence(
                    conn,
                    agent,
                    inbox_id,
                    turn,
                    replay_work=replay_work,
                    need_reply=need_reply,
                    need_timestamp=need_timestamp,
                )
            empty = ResolvedTurnEvidence(
                reply=None, reply_unavailable=False, work=None, input_timestamp=None
            )
            if (
                fact is None
                or live is None
                or not need_reply
                or live.status is not HostTurnStatus.COMPLETED
                or live.publication_id is None
                or live.result is None
                or live.result.reply_ref is None
            ):
                return empty
            return _LiveTurnSnapshot(live)

    async def _live_turn_evidence(
        self,
        agent: UUID,
        snapshot: _LiveTurnSnapshot,
        *,
        authorize: HostScopeCheck | None,
    ) -> ResolvedTurnEvidence:
        if self.live_reply is None:
            return ResolvedTurnEvidence(
                reply=None, reply_unavailable=True, work=None, input_timestamp=None
            )
        try:
            reply = await self.live_reply(agent, snapshot.live.inbox_id, authorize=authorize)
        except (LookupError, OSError, RuntimeError, ValueError):
            reply = None
        return ResolvedTurnEvidence(
            reply=reply or None,
            reply_unavailable=not reply,
            work=None,
            input_timestamp=None,
        )

    def _turn_evidence(
        self,
        conn: Connection,
        agent: UUID,
        inbox_id: int,
        turn: ProjectedTurn,
        *,
        replay_work: bool,
        need_reply: bool,
        need_timestamp: bool,
    ) -> ResolvedTurnEvidence:
        completed = turn.status is ProjectedTurnStatus.COMPLETED
        published = completed and turn.publication_id is not None
        evidence = self.evidence(agent, conn)
        if evidence is None:
            return ResolvedTurnEvidence(
                reply=None,
                reply_unavailable=need_reply and published,
                work=None,
                input_timestamp=None,
            )
        reply = read_projected_reply(conn, inbox_id, evidence) if need_reply and published else None
        work = read_projected_work(conn, inbox_id, evidence) if replay_work and completed else None
        timestamp = (
            read_projected_input_timestamp(conn, inbox_id, evidence) if need_timestamp else None
        )
        return ResolvedTurnEvidence(
            reply=reply,
            reply_unavailable=need_reply and published and reply is None,
            work=work,
            input_timestamp=timestamp,
        )

    async def resolve_cli_reply(self, agent: UUID, turn: CliTurn) -> str | None:
        if self.cli_reply is None:
            raise LookupError("host-local reply resolver is unavailable")
        return await self.cli_reply(agent, turn.result)

    async def read_latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        def snapshot() -> tuple[str, object]:
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                row = object_of(
                    conn.execute(
                        "SELECT seq, publication_id FROM agent_timeline_row "
                        "WHERE publication_id IS NOT NULL ORDER BY seq DESC LIMIT 1"
                    ).fetchone
                )
                if row is None:
                    return ("text", read_latest_prior_reply(conn, agent))
                match row:
                    case (int() as seq, int() as publication_id):
                        pass
                    case _:
                        raise ValueError("Malformed latest publication timeline row")
                publication = publication_by_id(conn, publication_id)
                if publication is None:
                    raise ValueError("Latest publication timeline row has no publication")
                if publication.content is not None:
                    return ("text", publication.content)
                projected = read_projected_turn_for_publication(conn, publication_id)
                if projected is not None and projected.status is ProjectedTurnStatus.COMPLETED:
                    inputs = read_projected_turn_inputs(conn, projected.turn_key)
                    if not inputs:
                        return ("text", None)
                    if projected.result.harness == "meiva":
                        return ("meiva", _LatestMeiva(projected.result, tuple(inputs)))
                    return ("projected", inputs[0])
                cli = read_cli_turn(conn, publication_id, timeline_seq=seq)
                if cli is not None:
                    return ("cli", cli)
                if has_turn_schema(conn):
                    match object_of(
                        conn.execute(
                            "SELECT inbox_id FROM host_turns WHERE publication_id = ?",
                            (publication_id,),
                        ).fetchone
                    ):
                        case (int() as inbox_id,):
                            return ("live", inbox_id)
                        case None:
                            pass
                        case _:
                            raise ValueError("Malformed host turn publication row")
                return ("text", None)

        kind, value = await asyncio.to_thread(snapshot)
        if kind == "text":
            return None if value is None else str(value)
        if kind == "cli":
            if not isinstance(value, CliTurn):
                raise ValueError("Malformed CLI turn timeline row")
            try:
                reply = await self.resolve_cli_reply(agent, value)
            except (LookupError, OSError, RuntimeError, ValueError):
                reply = None
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize):
                return reply or None
        if kind == "meiva":
            if not isinstance(value, _LatestMeiva):
                raise TypeError("Malformed Meiva latest reply row")
            database = None if self.meiva_database is None else self.meiva_database(agent)
            if database is None:
                return None
            reply = await asyncio.to_thread(meiva_reply, database, value.result, value.inputs)
            return reply or None
        if not isinstance(value, int):
            raise TypeError("Malformed projected timeline row")
        resolved = await self.resolve_turn(
            agent,
            value,
            authorize=authorize,
            replay_work=False,
            need_reply=True,
            need_timestamp=False,
        )
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize):
            return resolved.reply or None


@dataclass(frozen=True, slots=True)
class _SeqRow:
    seq: int


@dataclass(frozen=True, slots=True)
class _LiveTurnSnapshot:
    live: HostTurnRecord


@dataclass(frozen=True, slots=True)
class _LatestMeiva:
    result: ProjectedTurnResult
    inputs: tuple[int, ...]


def projection_sources(
    profile: HostHarnessConfig | None,
) -> dict[str, ExternalRecordSource]:
    if profile is None:
        return {}
    sources: dict[str, ExternalRecordSource] = {}
    claude_home = profile.record_provider_home("claude_code")
    if claude_home is not None:
        sources["claude_code"] = ExternalRecordSource("claude_code", claude_home, profile.workspace)
    codex_home = profile.record_provider_home("codex")
    if codex_home is not None:
        sources["codex"] = ExternalRecordSource("codex", codex_home, profile.workspace)
    agy_home = profile.record_provider_home("antigravity")
    if agy_home is not None:
        sources["antigravity"] = ExternalRecordSource("antigravity", agy_home, profile.workspace)
    return sources


def runtime_projection(
    writes: HostLocalWrites,
    source: ProjectionSourceResolver,
    cli_reply: CliReplyResolver,
    now: Callable[[], datetime],
    live_reply: LiveReplyReader | None = None,
    meiva_database: Callable[[UUID], Path | None] | None = None,
) -> ProjectionReader:
    return ProjectionReader(
        writes,
        evidence=record_evidence_factory(source),
        cli_reply=cli_reply,
        live_reply=live_reply,
        now=now,
        meiva_database=meiva_database,
    )
