# meiva:link base/cluster/docs/peer-contract.md

import sqlite3
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.cluster.authority.peer_contract.cluster_read import (
    ClusterReadError,
    ClusterReadQuery,
    Scalar,
    VerifiedOwnerReadPage,
    public_row_id,
)
from base.cluster.authority.peer_contract.placement import PlacementPrefix
from base.cluster.authority.peer_contract.trust import (
    MembershipRevision,
    body_digest,
    canonical_json,
)
from base.db.sqlite.write import WriteConnectionRejectedError, write_transaction
from base.host.boundary.untyped import object_of

_SCOPE_SCHEMA = """
CREATE TABLE IF NOT EXISTS cluster_read_watermarks (
    cluster TEXT NOT NULL,
    stream TEXT NOT NULL,
    scope TEXT NOT NULL,
    node TEXT NOT NULL,
    generation INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    digest TEXT,
    PRIMARY KEY (cluster, stream, scope)
) STRICT, WITHOUT ROWID
"""

_MEMBERSHIP_SCHEMA = """
CREATE TABLE IF NOT EXISTS cluster_read_membership (
    cluster TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    digest TEXT NOT NULL
) STRICT, WITHOUT ROWID
"""


_PLACEMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS cluster_read_placement (
    cluster TEXT NOT NULL,
    agent TEXT NOT NULL,
    generation INTEGER NOT NULL,
    digest TEXT NOT NULL,
    PRIMARY KEY (cluster, agent)
) STRICT, WITHOUT ROWID
"""


@dataclass(frozen=True, slots=True)
class _ScopeWitness:
    scope: str
    generation: int
    revision: int
    digest: str | None


def _scope_witnesses(
    query: ClusterReadQuery, page: VerifiedOwnerReadPage
) -> tuple[_ScopeWitness, ...]:
    rows = sorted(page.page.rows, key=lambda row: public_row_id(page.node, query, row))
    by_agent: dict[UUID | None, list[dict[str, Scalar]]] = {
        scope.agent: [] for scope in page.page.scopes
    }
    for row in rows:
        by_agent[row.agent].append(row.values)
    return tuple(
        _ScopeWitness(
            f"machine:{page.node}" if scope.agent is None else f"agent:{scope.agent}",
            scope.generation,
            scope.revision,
            None
            if query.schedule_id is not None
            else body_digest(
                canonical_json({"paused": scope.paused, "rows": by_agent[scope.agent]})
            ),
        )
        for scope in page.page.scopes
    )


def _record_membership(conn: sqlite3.Connection, membership: MembershipRevision) -> None:
    cursor = conn.execute(
        "SELECT version, digest FROM cluster_read_membership WHERE cluster = ?",
        (membership.cluster_id,),
    )
    prior = object_of(cursor.fetchone)
    match prior:
        case None:
            pass
        case (int() as version, str() as digest):
            if version > membership.version or (
                version == membership.version and digest != membership.digest
            ):
                raise ClusterReadError(
                    "cluster read membership precedes or conflicts with its floor"
                )
        case _:
            raise ClusterReadError("cluster read membership floor is malformed")
    _ = conn.execute(
        """
        INSERT INTO cluster_read_membership (cluster, version, digest) VALUES (?, ?, ?)
        ON CONFLICT (cluster) DO UPDATE SET version = excluded.version, digest = excluded.digest
        """,
        (membership.cluster_id, membership.version, membership.digest),
    )


def _record_placement(conn: sqlite3.Connection, placement: PlacementPrefix) -> None:
    key = (placement.cluster_id, str(placement.agent))
    cursor = conn.execute(
        "SELECT generation, digest FROM cluster_read_placement WHERE cluster = ? AND agent = ?", key
    )
    match object_of(cursor.fetchone):
        case None:
            pass
        case (int() as generation, str() as digest) if generation >= 0:
            if generation > placement.generation or placement.digests[generation] != digest:
                raise ClusterReadError(
                    "cluster read placement precedes or conflicts with its floor"
                )
        case _:
            raise ClusterReadError("cluster read placement floor is malformed")
    _ = conn.execute(
        """
        INSERT INTO cluster_read_placement (cluster, agent, generation, digest) VALUES (?, ?, ?, ?)
        ON CONFLICT (cluster, agent) DO UPDATE SET generation = excluded.generation,
          digest = excluded.digest
        """,
        (*key, placement.generation, placement.digests[-1]),
    )


def _record_scope(
    conn: sqlite3.Connection,
    membership: MembershipRevision,
    query: ClusterReadQuery,
    node: str,
    witness: _ScopeWitness,
) -> None:
    key = (membership.cluster_id, query.stream, witness.scope)
    cursor = conn.execute(
        """
        SELECT node, generation, revision, digest FROM cluster_read_watermarks
        WHERE cluster = ? AND stream = ? AND scope = ?
        """,
        key,
    )
    prior = object_of(cursor.fetchone)
    resolved_digest = witness.digest
    match prior:
        case None:
            pass
        case (str() as owner, int() as generation, int() as revision, (str() | None) as digest):
            if (generation, revision) > (witness.generation, witness.revision) or (
                generation == witness.generation and owner != node
            ):
                raise ClusterReadError("cluster read scope precedes or conflicts with its floor")
            if (generation, revision) == (witness.generation, witness.revision):
                if digest is not None and witness.digest not in {None, digest}:
                    raise ClusterReadError("equal cluster read revision has different content")
                resolved_digest = digest or witness.digest
        case _:
            raise ClusterReadError("cluster read scope floor is malformed")
    _ = conn.execute(
        """
        INSERT INTO cluster_read_watermarks (cluster, stream, scope, node, generation, revision, digest)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (cluster, stream, scope) DO UPDATE SET
          node = excluded.node, generation = excluded.generation,
          revision = excluded.revision, digest = excluded.digest
        """,
        (*key, node, witness.generation, witness.revision, resolved_digest),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class SQLiteReadFloor:
    database: Path
    gate: AbstractContextManager[object]
    darwin: bool
    timeout_s: float

    def accept(
        self,
        membership: MembershipRevision,
        query: ClusterReadQuery,
        pages: tuple[VerifiedOwnerReadPage, ...],
    ) -> None:
        witnesses = tuple((page.node, _scope_witnesses(query, page)) for page in pages)
        placements = tuple(prefix for page in pages for prefix in page.placements)
        try:
            with (
                self.gate,
                write_transaction(
                    self.database, darwin=self.darwin, timeout_s=self.timeout_s
                ) as conn,
            ):
                _ = conn.execute(_MEMBERSHIP_SCHEMA)
                _ = conn.execute(_SCOPE_SCHEMA)
                _ = conn.execute(_PLACEMENT_SCHEMA)
                _record_membership(conn, membership)
                for placement in placements:
                    _record_placement(conn, placement)
                for node, scopes in witnesses:
                    for scope in scopes:
                        _record_scope(conn, membership, query, node, scope)
        except (sqlite3.Error, WriteConnectionRejectedError) as exc:
            raise ClusterReadError("cluster read revision floor is unavailable") from exc
