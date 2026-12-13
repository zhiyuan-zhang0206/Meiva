import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection, Error
from uuid import UUID

from base.agents.incarnation.owner_sdk import (
    AgentDirectoryRead,
    AgentDirectoryRow,
    OwnerSDKRead,
    OwnerSDKRefusal,
    ReadAgentDirectory,
    ReadScheduleDetails,
    ScheduleDirectoryRead,
)
from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.cluster_read import (
    ClusterReadError,
    ClusterReadQuery,
    CollaborationSearch,
    OwnerPlacementEvidence,
    OwnerReadPage,
    OwnerReadRow,
    OwnerReadScope,
    SignedPlacement,
    VerifiedOwnerReadPage,
)
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.placement import PlacementLink, PlacementPrefix
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import ClusterTrust, body_digest, canonical_json
from base.daemon.health import RouteHandler
from base.daemon.schedules.occurrence import OccurrenceKey
from base.daemon.schedules.owner_read import (
    ScheduleReadRow,
    ScheduleReadUnavailableError,
    read_local_schedule_rows,
)
from base.daemon.schedules.sqlite_store import MachineScheduleScope
from base.db.sqlite.write import read_transaction
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    has_turn_schema,
    latest_turn,
    read_directory_activity,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerTurnStatus

from .config import AgentConfig, ClusterReadConfig, DirectoryCapability, DirectoryFacts, NodeConfig
from .history import read_verified_directory_facts
from .peer.cluster_read import ClusterReadCollector, cluster_read_exchange, cluster_read_peer_route
from .peer.read_floor import SQLiteReadFloor


@dataclass(frozen=True, slots=True)
class LocalClusterProjection:
    node: OwnerLocalNode
    config: ClusterReadConfig
    aliases: LegacyAgentAliases
    local_agents: Sequence[AgentConfig]
    known_agents: frozenset[UUID]
    active_agents: frozenset[UUID]
    euid: int
    collaboration_roster: frozenset[UUID] = frozenset()
    roster_digest: str | None = None
    full_reads: bool = True

    def read_trust(self) -> ClusterTrust:
        with read_transaction(self.node.node_database, timeout_s=self.node.timeout_s) as conn:
            trust = self.node.membership.read(conn)
        if trust is None:
            raise ClusterReadError("Cluster membership is unavailable")
        return trust

    def held_placement(self, agent: UUID) -> PlacementPrefix | None:
        if agent not in self.known_agents:
            return None
        with self.node.commit_gate:
            return self._placement(agent)

    async def project(self, query: ClusterReadQuery) -> OwnerReadPage:
        try:
            return await asyncio.to_thread(self._project, query)
        except (Error, OSError, ValueError, ScheduleReadUnavailableError) as exc:
            raise ClusterReadError("Local cluster directory projection is unavailable") from exc

    def _project(self, query: ClusterReadQuery) -> OwnerReadPage:
        search = query.search
        if search is not None:
            return self._project_collaborators(query, search)
        if not self.full_reads:
            raise ClusterReadError("Full legacy directory and schedule reads are disabled")
        with self.node.commit_gate:
            scopes, rows = self._machine_scope(query)
            evidence: list[OwnerPlacementEvidence] = []
            for entry in sorted(self.local_agents, key=lambda entry: entry.agent):
                result = self._agent_scope(entry, query)
                if result is not None:
                    scope, facts, proof = result
                    scopes.append(scope)
                    rows.extend(facts)
                    evidence.append(proof)
            if query.schedule_id is not None:
                rows = [row for row in rows if row.values.get("id") == query.schedule_id]
            return OwnerReadPage(scopes=tuple(scopes), rows=tuple(rows), placements=tuple(evidence))

    def _project_collaborators(
        self, query: ClusterReadQuery, search: CollaborationSearch
    ) -> OwnerReadPage:
        if self.roster_digest is None:
            raise ClusterReadError("Configured Agent collaboration is disabled")
        candidates = sorted(
            self._matching_collaborators(search), key=lambda item: item[0], reverse=True
        )
        with self.node.commit_gate:
            scopes = [OwnerReadScope(agent=None, generation=0, revision=0)]
            rows: list[OwnerReadRow] = []
            evidence: list[OwnerPlacementEvidence] = []
            for _, entry in candidates[: search.limit + 1]:
                result = self._agent_scope(entry, query)
                if result is None:
                    raise ClusterReadError(
                        "Configured Agent no longer has its expected local placement"
                    )
                scope, facts, proof = result
                scopes.append(scope)
                rows.extend(facts)
                evidence.append(proof)
            return OwnerReadPage(
                roster_digest=self.roster_digest,
                scopes=tuple(scopes),
                rows=tuple(rows),
                placements=tuple(evidence),
            )

    def _matching_collaborators(
        self, search: CollaborationSearch
    ) -> Iterable[tuple[int, AgentConfig]]:
        query = search.query.strip().lower()
        identifier = _numeric_query(query)
        for entry in self.local_agents:
            if not entry.activate or entry.agent not in self.collaboration_roster:
                continue
            alias = self.aliases.by_agent[entry.agent]
            if search.before_id is not None and alias >= search.before_id:
                continue
            facts = entry.directory_facts
            if facts is None:
                raise ClusterReadError(
                    "Configured Agent is missing its reviewed directory metadata"
                )
            if _matches_directory(
                alias, facts.label, search, query, identifier, visible=facts.display_to_user
            ):
                yield alias, entry

    def _machine_scope(
        self, query: ClusterReadQuery
    ) -> tuple[list[OwnerReadScope], list[OwnerReadRow]]:
        node = self.node
        paused = self.config.machine_paused
        with read_transaction(node.node_database, timeout_s=node.timeout_s) as conn:
            trust = node.membership.read(conn)
            if trust is None:
                raise ClusterReadError("Machine directory requires committed membership")
            _ = trust.require_active(node.local_node)
            MachineScheduleScope(trust.cluster_id, node.local_node, paused).require(conn)
            if query.kind == "agents":
                return [OwnerReadScope(agent=None, generation=0, revision=0)], []
            scope, rows = self._schedule_scope(conn, None, 0, paused=paused)
            return [scope], rows

    def _agent_scope(
        self, entry: AgentConfig, query: ClusterReadQuery
    ) -> tuple[OwnerReadScope, list[OwnerReadRow], OwnerPlacementEvidence] | None:
        agent, node = entry.agent, self.node
        alias = self.aliases.by_agent.get(agent)
        if alias is None:
            return None
        database = self._agent_database(agent)
        authority = AgentAuthorityStore(node.membership.cluster_id, agent, node.local_node)
        with read_transaction(database, timeout_s=node.timeout_s) as conn:
            state, chain = authority.read_placement_evidence(conn)
            generation = state.placement.generation
            if state.placement.owner_node != node.local_node:
                return None
            if entry.directory_only != (state.status is AuthorityStatus.DIRECTORY_ONLY):
                raise ClusterReadError(
                    "Agent directory custody differs from its committed authority"
                )
            if state.status is AuthorityStatus.RELINQUISHED and (entry.activate or generation != 0):
                raise ClusterReadError("Agent has not committed local read authority")
            if query.stream in ("agents", "collaboration"):
                scope, rows = self._directory_scope(conn, entry, alias, chain, generation)
            else:
                scope, rows = self._schedule_scope(conn, agent, generation, paused=False)
            return scope, rows, _placement_evidence(agent, chain)

    def _directory_scope(
        self,
        conn: Connection,
        entry: AgentConfig,
        alias: int,
        chain: Sequence[PlacementLink],
        generation: int,
    ) -> tuple[OwnerReadScope, list[OwnerReadRow]]:
        facts = self._directory_facts(conn, entry, alias, chain)
        activity = read_directory_activity(conn)
        turn = latest_turn(conn) if has_turn_schema(conn) else None
        if turn is not None and (activity is None or turn.generation > generation):
            raise ClusterReadError("Agent runtime activity is unverified")
        revision, last_active = activity or (0, facts.last_active_at)
        status = (
            "running" if turn is not None and turn.status is OwnerTurnStatus.RUNNING else "idling"
        )
        if status == "running" and (
            turn is None or turn.generation != generation or entry.agent not in self.active_agents
        ):
            raise ClusterReadError("A running turn has no current Agent execution owner")
        row = AgentDirectoryRow(
            agent_id=alias,
            label=facts.label,
            status=status,
            spawner=facts.spawner,
            machine=self.node.local_node,
            last_active_at=max(last_active, facts.last_active_at),
            display_to_user=facts.display_to_user,
            original_machine=facts.original_machine if entry.directory_only else None,
        )
        return OwnerReadScope(agent=entry.agent, generation=generation, revision=revision), [
            OwnerReadRow(
                agent=entry.agent,
                generation=generation,
                values=row.model_dump(
                    mode="json", exclude={"original_machine"} if not entry.directory_only else None
                ),
            )
        ]

    def _directory_facts(
        self, conn: Connection, entry: AgentConfig, alias: int, chain: Sequence[PlacementLink]
    ) -> DirectoryFacts:
        if entry.directory_facts is not None:
            return entry.directory_facts
        if entry.directory_source_sha256 is None or entry.migration_receipt_sha256 is None:
            raise ClusterReadError("Agent directory metadata is unavailable")
        return read_verified_directory_facts(
            conn,
            self._agent_database(entry.agent).parent,
            entry.agent,
            chain,
            entry.migration_receipt_sha256,
            entry.directory_source_sha256,
            alias=alias,
            euid=self.euid,
            directory_only=entry.directory_only,
        )

    def _schedule_scope(
        self,
        conn: Connection,
        agent: UUID | None,
        generation: int,
        *,
        paused: bool,
    ) -> tuple[OwnerReadScope, list[OwnerReadRow]]:
        facts = read_local_schedule_rows(
            conn,
            machine=self.node.local_node,
            owner_agent_id=None if agent is None else self.aliases.by_agent[agent],
            generation=generation,
            paused=paused,
        )
        return OwnerReadScope(
            agent=agent, generation=generation, revision=facts.revision, paused=paused
        ), [
            OwnerReadRow(agent=agent, generation=generation, values=row.model_dump(mode="json"))
            for row in facts.rows
        ]

    def _agent_database(self, agent: UUID) -> Path:
        database = self.node.agent_state_dir / str(agent) / "agent.db"
        if database.resolve() != database or not database.is_file():
            raise ClusterReadError("Agent directory database is unavailable")
        return database

    async def authorize_pages(
        self, query: ClusterReadQuery, pages: tuple[VerifiedOwnerReadPage, ...]
    ) -> None:
        await asyncio.to_thread(self._authorize_pages, query, pages)

    def _authorize_pages(
        self, query: ClusterReadQuery, pages: tuple[VerifiedOwnerReadPage, ...]
    ) -> None:
        if query.search is not None:
            self._authorize_collaborators(query.search, pages)
            return
        placements = [prefix for page in pages for prefix in page.placements]
        roster = {prefix.agent: prefix for prefix in placements}
        if len(roster) != len(placements) or roster.keys() != self.aliases.by_agent.keys():
            raise ClusterReadError(
                "Cluster directory does not cover the complete signed Agent roster"
            )
        with self.node.commit_gate:
            self._authorize_placements(roster)
        if query.kind == "agents":
            self._authorize_agent_rows(page_rows(pages))
        else:
            self._authorize_schedule_rows(page_rows(pages))

    def _authorize_collaborators(
        self, search: CollaborationSearch, pages: tuple[VerifiedOwnerReadPage, ...]
    ) -> None:
        if self.roster_digest is None or any(
            page.page.roster_digest != self.roster_digest for page in pages
        ):
            raise ClusterReadError("Nodes disagree on the configured signed Agent roster")
        placements = {prefix.agent: prefix for page in pages for prefix in page.placements}
        rows = page_rows(pages)
        if len(rows) != len(placements) or not placements.keys() <= self.collaboration_roster:
            raise ClusterReadError("Configured Agent page exceeds its signed scope")
        with self.node.commit_gate:
            self._authorize_placements(placements)
        query = search.query.strip().lower()
        identifier = _numeric_query(query)
        for row in rows:
            facts = self._verified_agent_row(row)
            if facts.original_machine is not None or not _matches_directory(
                facts.agent_id,
                facts.label,
                search,
                query,
                identifier,
                visible=facts.display_to_user,
            ):
                raise ClusterReadError("Configured Agent row is outside the requested page")

    def _authorize_placements(self, roster: dict[UUID, PlacementPrefix]) -> None:
        for agent in self.known_agents & roster.keys():
            held = self._placement(agent)
            offered = roster[agent]
            if (
                held.generation > offered.generation
                or offered.digests[: len(held.digests)] != held.digests
            ):
                raise ClusterReadError(
                    "Cluster directory placement is behind or conflicts with the committed route"
                )

    def _placement(self, agent: UUID) -> PlacementPrefix:
        authority = AgentAuthorityStore(
            self.node.membership.cluster_id, agent, self.node.local_node
        )
        with read_transaction(self._agent_database(agent), timeout_s=self.node.timeout_s) as conn:
            return authority.read(conn).placement

    def _authorize_agent_rows(self, rows: Sequence[OwnerReadRow]) -> None:
        if len(rows) != len(self.aliases.by_agent):
            raise ClusterReadError("Cluster Agent directory is incomplete")
        for row in rows:
            facts = self._verified_agent_row(row)
            if facts.original_machine is not None and facts.status != "idling":
                raise ClusterReadError("Directory-only Agent has a running status")

    def _verified_agent_row(self, row: OwnerReadRow) -> AgentDirectoryRow:
        facts = AgentDirectoryRow.model_validate_json(canonical_json(dict(row.values)))
        if row.agent is None or self.aliases.by_agent.get(row.agent) != facts.agent_id:
            raise ClusterReadError("Directory Agent number differs from its signed alias")
        return facts

    def _authorize_schedule_rows(self, rows: Sequence[OwnerReadRow]) -> None:
        for row in rows:
            facts = ScheduleReadRow.model_validate_json(canonical_json(dict(row.values)))
            owner = None if row.agent is None else self.aliases.by_agent[row.agent]
            if facts.owner_agent_id != owner:
                raise ClusterReadError(
                    "Schedule directory Agent owner differs from its signed alias"
                )


def _placement_evidence(agent: UUID, chain: Sequence[PlacementLink]) -> OwnerPlacementEvidence:
    return OwnerPlacementEvidence(
        agent=agent,
        links=tuple(
            SignedPlacement(payload=link.signing_bytes().decode(), signature=link.signature.hex())
            for link in chain
        ),
    )


def page_rows(pages: Sequence[VerifiedOwnerReadPage]) -> tuple[OwnerReadRow, ...]:
    return tuple(row for page in pages for row in page.page.rows)


@dataclass(frozen=True, slots=True)
class ClusterSDKDirectory:
    local_node: str
    config: ClusterReadConfig
    collect: Callable[[ClusterReadQuery], Awaitable[tuple[VerifiedOwnerReadPage, ...]]]
    uncovered_legacy_count: int = 0

    async def read_collaborators(self, request: ReadAgentDirectory) -> AgentDirectoryRead:
        search = CollaborationSearch(
            display_to_user=request.display_to_user,
            query=request.query,
            before_id=request.before_id,
            limit=request.limit,
        )
        rows = page_rows(await self.collect(ClusterReadQuery(kind="collaboration", search=search)))
        return _agent_page(rows, request).model_copy(
            update={
                "scope": "configured",
                "uncovered_legacy_count": self.uncovered_legacy_count,
            }
        )

    def capabilities(
        self, owner: str | UUID, slot: OccurrenceKey
    ) -> frozenset[DirectoryCapability]:
        if isinstance(owner, UUID):
            grants = self.config.agent_readers.get(owner, {})
        elif owner == self.local_node:
            grants = self.config.machine_readers
        else:
            return frozenset()
        return grants.get(slot.schedule_id, frozenset())

    async def read(
        self, request: OwnerSDKRead
    ) -> AgentDirectoryRead | ScheduleDirectoryRead | OwnerSDKRefusal:
        query = ClusterReadQuery(
            kind="agents" if isinstance(request, ReadAgentDirectory) else "schedules"
        )
        rows = page_rows(await self.collect(query))
        if isinstance(request, ReadAgentDirectory):
            return _agent_page(rows, request)
        schedules = sorted(
            (ScheduleReadRow.model_validate_json(canonical_json(dict(row.values))) for row in rows),
            key=lambda item: item.id,
            reverse=True,
        )
        if isinstance(request, ReadScheduleDetails):
            schedules = [item for item in schedules if item.id == request.schedule_id]
            if not schedules:
                return OwnerSDKRefusal(reason="schedule_not_found")
        return ScheduleDirectoryRead(rows=tuple(item.model_dump(mode="json") for item in schedules))


@dataclass(frozen=True, slots=True)
class ClusterReadPeer:
    directory: ClusterSDKDirectory
    route: RouteHandler


def local_cluster_projection(
    config: NodeConfig,
    node: OwnerLocalNode,
    aliases: LegacyAgentAliases | None,
    active: frozenset[UUID],
    *,
    euid: int,
    has_nonce: bool,
) -> LocalClusterProjection | None:
    read = config.cluster_read
    if read is not None and (aliases is None or not has_nonce):
        raise ValueError("cluster reads require verified aliases and process randomness")
    if aliases is None or not has_nonce:
        return None
    peer = config.peer
    collaboration = config.enable_sdk and peer is not None
    if read is None:
        if not collaboration or peer is None:
            return None
        read = ClusterReadConfig(expected_nodes=frozenset({config.node, *peer.endpoints}))
    known_agents = frozenset(item.agent for item in (*config.agents, *config.routes))
    roster, digest = (
        _configured_roster(config, aliases) if collaboration else (frozenset[UUID](), None)
    )
    return LocalClusterProjection(
        node,
        read,
        aliases,
        config.agents,
        known_agents,
        active,
        euid,
        roster,
        digest,
        full_reads=config.cluster_read is not None,
    )


def _configured_roster(
    config: NodeConfig, aliases: LegacyAgentAliases
) -> tuple[frozenset[UUID], str]:
    configured = [*config.routes, *(entry for entry in config.agents if entry.activate)]
    agents: set[UUID] = set()
    claims: list[tuple[int, str, str]] = []
    for entry in configured:
        alias = aliases.by_agent.get(entry.agent)
        if alias is None:
            continue
        head = entry.chain()[-1]
        agents.add(entry.agent)
        claims.append((alias, str(entry.agent), body_digest(head.signing_bytes() + head.signature)))
    return frozenset(agents), body_digest(
        canonical_json({"aliases": aliases.digest, "entries": sorted(claims)})
    )


def cluster_read_peer(
    projection: LocalClusterProjection,
    exchange: AgentMessagePeerExchange,
    sign: Callable[[bytes], bytes],
    nonce: Callable[[], str],
) -> ClusterReadPeer:
    node, config = projection.node, projection.config
    collector = ClusterReadCollector(
        node=node.local_node,
        expected_nodes=config.expected_nodes,
        read_trust=projection.read_trust,
        sign=sign,
        nonce=nonce,
        exchange=cluster_read_exchange(exchange),
        read_local=projection.project,
        authorize_pages=projection.authorize_pages,
        held_placement=projection.held_placement,
        floor=SQLiteReadFloor(
            database=node.node_database,
            gate=node.commit_gate,
            darwin=node.darwin,
            timeout_s=node.timeout_s,
        ),
    )
    peer = cluster_read_peer_route(
        node=node.local_node,
        allowed=config.expected_nodes,
        read_trust=projection.read_trust,
        project=projection.project,
        sign=sign,
        held_placement=projection.held_placement,
    )
    uncovered = len(projection.aliases.by_agent) - len(projection.collaboration_roster)
    return ClusterReadPeer(
        ClusterSDKDirectory(node.local_node, config, collector.collect, uncovered), peer
    )


def _agent_page(rows: Sequence[OwnerReadRow], request: ReadAgentDirectory) -> AgentDirectoryRead:
    query = request.query.strip().lower()
    identifier = _numeric_query(query)
    selected = sorted(
        (AgentDirectoryRow.model_validate_json(canonical_json(dict(row.values))) for row in rows),
        key=lambda row: row.agent_id,
        reverse=True,
    )
    selected = [
        row
        for row in selected
        if _matches_directory(
            row.agent_id, row.label, request, query, identifier, visible=row.display_to_user
        )
    ]
    return AgentDirectoryRead(
        agents=tuple(selected[: request.limit]),
        next_cursor=selected[request.limit - 1].agent_id if len(selected) > request.limit else None,
    )


def _numeric_query(query: str) -> int | None:
    token = query.removeprefix("#")
    return int(token) if len(token) <= 19 and token.isascii() and token.isdecimal() else None


def _matches_directory(
    alias: int,
    label: str | None,
    request: ReadAgentDirectory | CollaborationSearch,
    query: str,
    identifier: int | None,
    *,
    visible: bool,
) -> bool:
    return (
        (request.display_to_user is None or visible == request.display_to_user)
        and (request.before_id is None or alias < request.before_id)
        and (not query or alias == identifier or query in (label or "").lower())
    )
