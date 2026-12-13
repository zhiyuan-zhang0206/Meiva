from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from sqlite3 import Connection

from base.cluster.authority.peer_contract.authority import AuthorityState, AuthorityStatus
from base.cluster.authority.peer_contract.placement import (
    PlacementLink,
    PlacementPrefix,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.daemon.schedules.owner_read_store import (
    ScheduleReadUnavailableError,
    rebind_schedule_reads,
    require_schedule_read_seal,
)
from base.db.sqlite.write import backup_to
from base.host.boundary.untyped import object_of, object_sequence

from .evidence import (
    HandoffAck,
    HandoffError,
    HandoffOffer,
    SignHandoff,
    sign_ack,
    unsigned_grant,
    verify_offer,
)
from .files import HandoffTrees, copy_database, database_digest, temporary_database
from .journal import has_offer, read_outbound_offer, record_offer, record_received, require_intent
from .state import HandoffDatabase, HandoffNode


@dataclass(frozen=True, slots=True)
class HandoffReceiver:
    node: HandoffNode
    sign: SignHandoff

    def stage(self, offer: HandoffOffer, incoming_db: Path, *, trees: HandoffTrees) -> HandoffAck:
        cut = offer.cut
        if cut.target != self.node.local_node:
            raise HandoffError("handoff offer belongs to another target node")
        with self.node.locked_agent(cut.agent, receiving=True) as (trust, database, authority):
            verify_offer(trust, offer)
            target = _target_status(database, authority, offer)
            if not target.received:
                self._verify_trees(offer, trees)
                database.prepare_parent()
                self._copy_snapshot(trust, database, authority, offer, incoming_db, target)
                with database.write() as conn:
                    record_offer(conn, offer)
                    record_received(conn, offer)
            elif target.state is not None and target.state.placement.generation == cut.generation:
                self._verify_trees(offer, trees)
            return sign_ack(trust, offer, self.sign)

    def activate(
        self, offer: HandoffOffer, grant: PlacementLink, *, trees: HandoffTrees
    ) -> tuple[PlacementLink, ...]:
        cut = offer.cut
        if cut.target != self.node.local_node:
            raise HandoffError("handoff grant belongs to another target node")
        if replace(grant, signature=b"") != unsigned_grant(cut):
            raise HandoffError("placement grant differs from the staged offer")

        with self.node.locked_agent(cut.agent) as (trust, database, authority):
            verify_offer(trust, offer)
            with database.write() as conn:
                state, chain = authority.read_placement_evidence(conn)
                if state.status is AuthorityStatus.DIRECTORY_ONLY:
                    raise HandoffError("directory-only Agent cannot activate by handoff")
                if not has_offer(conn, offer):
                    raise HandoffError("target has no durable receipt for the handoff offer")
                already_active = state.writable and state.placement.generation == grant.generation
                if state.placement.generation == grant.generation:
                    if grant != chain[-1]:
                        raise HandoffError("grant differs from the observed placement")
                    accepted = chain
                else:
                    _require_frozen_cut(state, offer)
                    accepted = (*chain, grant)
                if not already_active:
                    self._verify_trees(offer, trees)
                    authority.activate(conn, trust=trust, chain=accepted)
                try:
                    rebind_schedule_reads(
                        conn,
                        source=cut.source,
                        target=cut.target,
                        generation=cut.generation,
                        already_active=already_active,
                    )
                except ScheduleReadUnavailableError as exc:
                    raise HandoffError(str(exc)) from exc
            return accepted

    def _verify_trees(self, offer: HandoffOffer, trees: HandoffTrees) -> None:
        fingerprints = trees.fingerprints(
            agent_state_dir=self.node.agent_state_dir, durable=True, darwin=self.node.darwin
        )
        if fingerprints != (offer.cut.workspace, offer.cut.provider):
            raise HandoffError("target workspace or provider tree differs from the signed cut")

    def _copy_snapshot(
        self,
        trust: ClusterTrust,
        database: HandoffDatabase,
        authority: AgentAuthorityStore,
        offer: HandoffOffer,
        incoming_db: Path,
        target: _TargetStatus,
    ) -> None:
        cut = offer.cut
        held = (
            PlacementPrefix(cut.cluster, cut.agent)
            if target.state is None
            else target.state.placement
        )
        with temporary_database(database.path.parent) as temp:
            copy_database(incoming_db, temp)
            if database_digest(temp) != cut.database:
                raise HandoffError("target database bytes differ from the signed cut")
            snapshot = HandoffDatabase(temp, self.node.darwin, self.node.timeout_s)
            with snapshot.read() as conn:
                state, chain = authority.read_placement_evidence(conn)
                _require_frozen_cut(state, offer)
                if verify_placement_chain(trust, held=held, chain=chain) != state.placement:
                    raise HandoffError("snapshot placement does not match its signed evidence")
                _verify_schedule_read_seal(conn, frozen_offer=offer)
                intent = require_intent(conn, cut.operation_key)
                if (intent.generation, intent.target, intent.offer) != (
                    cut.generation,
                    cut.target,
                    None,
                ):
                    raise HandoffError("snapshot has a different handoff intent")
                if target.returning is not None:
                    preceding = target.returning
                    verify_offer(trust, preceding)
                    old_intent = require_intent(conn, preceding.cut.operation_key)
                    if old_intent.offer != preceding or not has_offer(conn, preceding):
                        raise HandoffError(
                            "returning snapshot omitted previously acknowledged custody"
                        )
                _require_healthy_database(conn)
                backup_to(
                    conn, database.path, darwin=self.node.darwin, timeout_s=self.node.timeout_s
                )


@dataclass(frozen=True, slots=True)
class _TargetStatus:
    state: AuthorityState | None = None
    received: bool = False
    returning: HandoffOffer | None = None


def _target_status(
    database: HandoffDatabase, authority: AgentAuthorityStore, offer: HandoffOffer
) -> _TargetStatus:
    if not database.path.exists():
        return _TargetStatus()
    with database.read() as conn:
        tables = _schema_objects(conn)
        if not tables:
            return _TargetStatus()
        state = authority.read(conn)
        if state.status is AuthorityStatus.DIRECTORY_ONLY:
            raise HandoffError("handoff cannot replace directory-only Agent state")
        if ("handoff_received", "table") in tables and has_offer(conn, offer):
            return _verified_received_target(conn, state, offer)
        if (
            state.status is AuthorityStatus.FROZEN
            and state.placement.owner_node == offer.cut.source
            and ("handoff_intent", "table") in tables
        ):
            _require_frozen_cut(state, offer)
            _ = require_intent(conn, offer.cut.operation_key)
            return _TargetStatus(state=state)
        if state.status is AuthorityStatus.RELINQUISHED:
            if tables == {("owner_authority", "table"), ("placement_link", "table")}:
                return _TargetStatus(state=state)
            if ("handoff_intent", "table") in tables:
                preceding = _relinquished_cut(conn, authority, state, offer)
                if preceding is not None:
                    return _TargetStatus(state=state, returning=preceding)
        raise HandoffError("handoff would overwrite existing local agent state")


def _verify_schedule_read_seal(
    conn: Connection, *, frozen_offer: HandoffOffer | None = None
) -> None:
    try:
        scope = require_schedule_read_seal(conn)
    except ScheduleReadUnavailableError as exc:
        raise HandoffError(str(exc)) from exc
    if frozen_offer is None or scope is None:
        return
    cut = frozen_offer.cut
    if (scope[0], scope[2]) != (cut.source, cut.generation):
        raise HandoffError("schedule read scope differs from the signed transfer")


def _verified_received_target(
    conn: Connection, state: AuthorityState, offer: HandoffOffer
) -> _TargetStatus:
    if state.placement.generation > offer.cut.generation:
        _verify_schedule_read_seal(conn)
        grant = unsigned_grant(offer.cut)
        if state.placement.digests[grant.generation] != grant.digest():
            raise HandoffError("staged handoff was superseded by another placement")
    else:
        _require_frozen_cut(state, offer)
        _verify_schedule_read_seal(conn, frozen_offer=offer)
    return _TargetStatus(state=state, received=True)


def _relinquished_cut(
    conn: Connection, authority: AgentAuthorityStore, state: AuthorityState, offer: HandoffOffer
) -> HandoffOffer | None:
    cut = offer.cut
    if (state.placement.generation, state.placement.owner_node) != (cut.generation, cut.source):
        return None
    preceding = read_outbound_offer(conn, cut.generation - 1)
    if (
        preceding is None
        or preceding.cut.source != authority.local_node
        or unsigned_grant(preceding.cut).digest() != state.placement.digests[-1]
    ):
        return None
    return preceding


def _schema_objects(conn: Connection) -> set[tuple[str, str]]:
    rows = conn.execute("SELECT name, type FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'")
    output: set[tuple[str, str]] = set()
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as name, str() as kind):
                output.add((name, kind))
            case _:
                raise HandoffError("invalid destination database schema")
    return output


def _require_healthy_database(conn: Connection) -> None:
    if object_of(conn.execute("PRAGMA integrity_check").fetchall) != [("ok",)]:
        raise HandoffError("SQLite handoff snapshot failed integrity_check")
    if object_of(conn.execute("PRAGMA foreign_key_check").fetchone) is not None:
        raise HandoffError("SQLite handoff snapshot has invalid foreign keys")


def _require_frozen_cut(state: AuthorityState, offer: HandoffOffer) -> None:
    cut = offer.cut
    if (
        state.status is not AuthorityStatus.FROZEN
        or state.placement.owner_node != cut.source
        or state.placement.generation != cut.generation
        or state.placement.digests[-1] != cut.placement
    ):
        raise HandoffError("SQLite database does not contain the signed frozen source placement")
