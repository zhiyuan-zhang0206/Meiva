"""Read Chat timeline and last reply from stored turn and publication identities."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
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
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordCache,
    ExternalRecordReader,
    ExternalRecordSource,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HARNESS_HANDOFF_DELIVERED_KIND,
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_turn_projection import (
    ProjectedTurnEvidence,
    ProjectedTurnQuery,
    read_projected_input_timestamp,
    read_projected_reply,
    read_projected_work,
)
from services.agent_runner.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.session_config import HostHarnessConfig
from services.agent_runner.agent_host.invocation.settlement.delivery_projection import meiva_reply
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    projected_reply_created_at,
    read_projected_turn_for_inbox,
    read_projected_turn_for_publication,
    read_projected_turn_inputs,
    read_projected_work_steps,
)

type ProjectionEvidenceFactory = Callable[[UUID, Connection], ProjectedTurnEvidence | None]
type ProjectionSourceResolver = Callable[[UUID, str], ExternalRecordSource | None]


class LatestReplyReader(Protocol):
    async def __call__(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None: ...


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
    live: bool
    work_steps: tuple[TimelineItem, ...]
    may_replay_work: bool
    received_at: str | None = None
    reply_created_at: str | None = None
    timing: tuple[str, str | None] | None = None
    foreground_inbox_id: int | None = None
    timeline_seq: int = 0
    publication_seq: int | None = None

    @property
    def turn(self) -> ProjectedTurn | None:
        return self.projected

    @property
    def publication_id(self) -> int | None:
        return None if self.projected is None else self.projected.publication_id


@dataclass(frozen=True, slots=True)
class ProjectedReplyEntry:
    """A visible reply without an inbox row to carry it."""

    turn: ProjectedTurn
    publication_id: int
    created_at: str
    timeline_seq: int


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


def entry_status_value(projected: ProjectedTurn | None, *, live: bool) -> str:
    if projected is not None:
        return projected.status.value
    return "running" if live else "received"


def wire_turn_status(
    projected: ProjectedTurn | None, *, live: bool
) -> tuple[str, str | None, str | None]:
    if projected is not None:
        detail = projected.failure_detail
        if projected.status is ProjectedTurnStatus.COMPLETED:
            return "completed", None, detail
        if projected.status is ProjectedTurnStatus.INTERRUPTED:
            return "failed", "interrupted", detail
        reason = None if projected.failure_reason is None else projected.failure_reason.value
        return "failed", reason, detail
    return ("running" if live else "received"), None, None


def projected_turn_result(projected: ProjectedTurn | None) -> dict[str, object] | None:
    return None if projected is None else projected.result.model_dump(mode="json")


def _projected_entry(
    conn: Connection,
    agent: UUID,
    fact: HostInboundFact,
    seq: int,
    *,
    may_replay_work: bool,
    running: Callable[[UUID], frozenset[int]] | None = None,
    running_work: Callable[[UUID], Mapping[int, tuple[TimelineItem, ...]]] | None = None,
    running_timing: Callable[[UUID], Mapping[int, tuple[str, str | None]]] | None = None,
) -> ProjectedTimelineEntry:
    inbox_id = fact.receipt.inbox_id
    projected = read_projected_turn_for_inbox(conn, inbox_id)
    if projected is not None:
        live = False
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
        live = running is not None and inbox_id in running(agent)
        work = running_work(agent).get(inbox_id, ()) if live and running_work is not None else ()
        timing = (
            running_timing(agent).get(inbox_id) if live and running_timing is not None else None
        )
        publication_id, reply_created_at, foreground, replay = None, None, None, False
    received = read_inbound_received_times(conn, (inbox_id,)).get(inbox_id)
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
) -> ProjectedTimelineEntry | ProjectedReplyEntry | None:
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
            row.seq,
            may_replay_work=may_replay_work,
            running=running,
            running_work=running_work,
            running_timing=running_timing,
        )
    if row.publication_id is None:
        raise ValueError("Malformed projected reply timeline candidate")
    turn = read_projected_turn_for_publication(conn, row.publication_id)
    if turn is None:
        return None
    created_at = projected_reply_created_at(conn, turn)
    if created_at is None:
        raise ValueError("Projected reply has no publication timestamp")
    return ProjectedReplyEntry(turn, row.publication_id, created_at, row.seq)


def _read_timeline_rows(
    conn: Connection, *, cursor: int | None, descending: bool, limit: int, include_cli: bool
) -> tuple[TimelineRow, ...]:
    if cursor is not None and (type(cursor) is not int or not 0 <= cursor <= MAX_SEQ):
        raise ValueError("invalid timeline rows cursor")
    order = "DESC" if descending else "ASC"
    comparator = "<" if descending else ">"
    rows = object_sequence(
        conn.execute(
            f"""
        SELECT r.seq, r.kind, r.inbox_id, r.publication_id
        FROM agent_timeline_row AS r
        WHERE (
            r.kind = 'inbox' AND EXISTS (
                SELECT 1 FROM host_inbox AS i WHERE i.id = r.inbox_id AND i.kind <> ?
            )
            OR r.kind = 'reply' AND ? AND EXISTS (
                SELECT 1 FROM host_projected_turns AS t
                WHERE t.publication_id = r.publication_id
                  AND NOT EXISTS (
                    SELECT 1 FROM host_projected_turn_inputs AS i WHERE i.turn_key = t.turn_key
                  )
            )
        )
        AND (? IS NULL OR r.seq {comparator} ?)
        ORDER BY r.seq {order} LIMIT ?
        """,  # noqa: S608
            (HARNESS_HANDOFF_DELIVERED_KIND, include_cli, cursor, cursor, limit),
        ).fetchall()
    )
    candidates: list[TimelineRow] = []
    for row in rows:
        match row:
            case (int() as seq, "inbox", int() as inbox_id, None):
                candidates.append(TimelineRow(seq, "inbox", inbox_id))
            case (int() as seq, "reply", None, int() as publication_id):
                candidates.append(TimelineRow(seq, "reply", publication_id=publication_id))
            case _:
                raise ValueError("Malformed projected timeline row")
    return tuple(candidates)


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
) -> tuple[ProjectedTimelineEntry | ProjectedReplyEntry, ...]:
    """Read inbox and CLI-turn candidates for one page in stored sequence order."""
    if type(limit) is not int or not 0 < limit <= MAX_SEQ:
        raise ValueError("invalid timeline page size")
    rows = _read_timeline_rows(
        conn,
        cursor=cursor,
        descending=descending,
        limit=limit,
        include_cli=include_cli,
    )
    candidates: list[ProjectedTimelineEntry | ProjectedReplyEntry] = []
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
    return tuple(candidates)


@dataclass(frozen=True, slots=True)
class ProjectionReader:
    """The projection-backed reader the host runtime serves timeline and last-message reads."""

    writes: HostLocalWrites
    evidence: ProjectionEvidenceFactory = _no_evidence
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
    ) -> tuple[ProjectedTimelineEntry | ProjectedReplyEntry, ...]:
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
                if not running:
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
                    pass
                case _:
                    raise ValueError("Timeline inbox row has no stored sequence")
            return _projected_entry(
                conn,
                agent,
                fact,
                seq,
                may_replay_work=False,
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
        return await asyncio.to_thread(
            self._resolve_turn,
            agent,
            inbox_id,
            authorize,
            replay_work=replay_work,
            need_reply=need_reply,
            need_timestamp=need_timestamp,
        )

    def _resolve_turn(
        self,
        agent: UUID,
        inbox_id: int,
        authorize: HostScopeCheck | None,
        *,
        replay_work: bool,
        need_reply: bool,
        need_timestamp: bool,
    ) -> ResolvedTurnEvidence:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            turn = read_projected_turn_for_inbox(conn, inbox_id)
            if turn is None:
                return ResolvedTurnEvidence(
                    reply=None, reply_unavailable=False, work=None, input_timestamp=None
                )
            if turn.result.harness == "meiva":
                published = turn.publication_id is not None
                reply = (
                    self._read_published_reply(conn, agent, turn)
                    if need_reply and published
                    else None
                )
                return ResolvedTurnEvidence(
                    reply, need_reply and published and reply is None, None, None
                )
            return self._turn_evidence(
                conn,
                agent,
                inbox_id,
                turn,
                replay_work=replay_work,
                need_reply=need_reply,
                need_timestamp=need_timestamp,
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

    def _read_published_reply(
        self, conn: Connection, agent: UUID, turn: ProjectedTurn
    ) -> str | None:
        if turn.result.harness == "meiva":
            database = None if self.meiva_database is None else self.meiva_database(agent)
            if database is None:
                return None
            return meiva_reply(
                database, turn.result, read_projected_turn_inputs(conn, turn.turn_key)
            )
        evidence = self.evidence(agent, conn)
        return (
            None
            if evidence is None
            else evidence.read_reply(ProjectedTurnQuery(turn, None, None, ()))
        )

    async def resolve_projected_reply(self, agent: UUID, entry: ProjectedReplyEntry) -> str | None:
        def snapshot() -> str | None:
            with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
                return self._read_published_reply(conn, agent, entry.turn)

        return await asyncio.to_thread(snapshot)

    async def read_latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        def snapshot() -> str | None:
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                row = object_of(
                    conn.execute(
                        "SELECT publication_id FROM agent_timeline_row "
                        "WHERE publication_id IS NOT NULL ORDER BY seq DESC LIMIT 1"
                    ).fetchone
                )
                match row:
                    case None:
                        return read_latest_prior_reply(conn, agent)
                    case (int() as publication_id,):
                        pass
                    case _:
                        raise ValueError("Malformed latest publication timeline row")
                publication = publication_by_id(conn, publication_id)
                if publication is None:
                    raise ValueError("Latest publication timeline row has no publication")
                if publication.content is not None:
                    return publication.content
                turn = read_projected_turn_for_publication(conn, publication_id)
                if turn is None:
                    return None
                try:
                    return self._read_published_reply(conn, agent, turn)
                except (LookupError, OSError, RuntimeError, ValueError):
                    return None

        return await asyncio.to_thread(snapshot)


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
    now: Callable[[], datetime],
    meiva_database: Callable[[UUID], Path | None] | None = None,
) -> ProjectionReader:
    return ProjectionReader(
        writes,
        evidence=record_evidence_factory(source),
        now=now,
        meiva_database=meiva_database,
    )
