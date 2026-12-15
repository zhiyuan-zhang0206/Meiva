# meiva:link base/cluster/docs/peer-contract.md

from collections.abc import Sequence
from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.cluster.authority.peer_contract.authority import (
    AuthorityState,
    AuthorityStatus,
    AuthorityUpdate,
    activate_authority,
    freeze_authority,
    observe_supersession,
)
from base.cluster.authority.peer_contract.placement import (
    LinkKind,
    PlacementLink,
    PlacementPrefix,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.sqlite_write import atomic_authority_write
from base.cluster.authority.peer_contract.trust import ClusterTrust, PeerContractError, body_digest
from base.cluster.authority.peer_contract.wire import decode_placement_link
from base.host.boundary.untyped import object_of, object_sequence

__all__ = ["AgentAuthorityStore"]


@dataclass(frozen=True, slots=True)
class AgentAuthorityStore:
    cluster_id: str
    agent: UUID
    local_node: str

    def create_schema(self, connection: Connection) -> None:
        self._require_transaction(connection)
        _ = connection.execute("""
            -- domain-owner-ok: SQLite table/column names (placement_link.owner_node, owner_authority) are preserved until Wave 2B migration
            CREATE TABLE IF NOT EXISTS placement_link (
                generation INTEGER PRIMARY KEY CHECK (generation >= 0),
                digest TEXT NOT NULL,
                owner_node TEXT NOT NULL,
                payload BLOB NOT NULL,
                signature BLOB NOT NULL,
                evidence_digest TEXT NOT NULL
            ) STRICT
        """)
        _ = connection.execute("""
            CREATE TABLE IF NOT EXISTS owner_authority (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                cluster_id TEXT NOT NULL,
                agent TEXT NOT NULL,
                generation INTEGER REFERENCES placement_link(generation),
                status TEXT,
                CHECK ((generation IS NULL) = (status IS NULL))
            ) STRICT
        """)
        _ = connection.execute(
            "INSERT OR IGNORE INTO owner_authority (singleton, cluster_id, agent) VALUES (1, ?, ?)",
            (self.cluster_id, str(self.agent)),
        )
        _ = self.read(connection)

    def read(self, connection: Connection) -> AuthorityState:
        self._require_transaction(connection)
        row = connection.execute(
            "SELECT cluster_id, agent, generation, status FROM owner_authority WHERE singleton = 1"
        )
        match object_of(row.fetchone):
            case (
                str() as cluster_id,
                str() as agent,
                (int() | None) as generation,
                (str() | None) as status,
            ):
                if (cluster_id, agent) != (self.cluster_id, str(self.agent)):
                    raise PeerContractError("agent authority database belongs to another scope")
            case _:
                raise PeerContractError("agent authority scope is missing or malformed")

        host_node, digests = self._read_prefix(connection)
        prefix = PlacementPrefix(self.cluster_id, self.agent, host_node, digests)
        if generation is None and status is None and not digests:
            return AuthorityState(prefix, local_node=self.local_node)
        if (
            type(generation) is not int
            or generation != prefix.generation
            or not isinstance(status, str)
        ):
            raise PeerContractError("authority row does not match the accepted placement head")
        return AuthorityState(prefix, AuthorityStatus(status), local_node=self.local_node)

    def read_placement_evidence(
        self, connection: Connection
    ) -> tuple[AuthorityState, tuple[PlacementLink, ...]]:
        state = self.read(connection)
        rows = connection.execute(
            "SELECT payload, signature, evidence_digest FROM placement_link ORDER BY generation"
        )
        chain: list[PlacementLink] = []
        for index, row in enumerate(object_sequence(rows.fetchall())):
            match row:
                case (bytes() as payload, bytes() as signature, str() as evidence_digest):
                    link = decode_placement_link(payload, signature)
                    if body_digest(payload + signature) != evidence_digest:
                        raise PeerContractError(
                            "signed placement bytes differ from committed evidence"
                        )
                case _:
                    raise PeerContractError("accepted placement evidence is malformed")
            if (link.cluster_id, link.agent, link.generation) != (
                self.cluster_id,
                self.agent,
                index,
            ):
                raise PeerContractError(
                    "accepted placement evidence belongs to another scope or generation"
                )
            chain.append(link)
        if tuple(link.digest() for link in chain) != state.placement.digests:
            raise PeerContractError("signed placement evidence does not match the committed prefix")
        if chain and chain[-1].host_node != state.placement.host_node:
            raise PeerContractError("signed placement evidence does not match the committed host")
        return state, tuple(chain)

    def activate(
        self,
        connection: Connection,
        *,
        trust: ClusterTrust,
        chain: Sequence[PlacementLink],
    ) -> None:
        current = self.read(connection)
        update = activate_authority(trust, local_node=self.local_node, current=current, chain=chain)
        self._write_update(connection, current, update, chain)

    def observe(
        self, connection: Connection, *, trust: ClusterTrust, chain: Sequence[PlacementLink]
    ) -> None:
        current = self.read(connection)
        update = observe_supersession(trust, current=current, chain=chain)
        self._write_update(connection, current, update, chain)

    def freeze_for_transfer(self, connection: Connection) -> None:
        current = self.read(connection)
        if not current.writable:
            raise PeerContractError("ordinary transfer freeze requires active local authority")
        self._write_update(connection, current, freeze_authority(current), ())

    def seal_directory_only(self, connection: Connection, *, trust: ClusterTrust) -> None:
        current, chain = self.read_placement_evidence(connection)
        if (
            current.placement.host_node != self.local_node
            or len(chain) != 1
            or chain[0].kind is not LinkKind.ORIGIN
        ):
            raise PeerContractError("directory-only authority requires the local signed origin")
        _ = verify_placement_chain(
            trust, held=PlacementPrefix(self.cluster_id, self.agent), chain=chain
        )
        if current.status is AuthorityStatus.DIRECTORY_ONLY:
            return
        if current.status is not AuthorityStatus.RELINQUISHED:
            raise PeerContractError("directory-only authority requires a staged inactive Agent")
        self._write_update(
            connection,
            current,
            AuthorityUpdate(current.placement, AuthorityStatus.DIRECTORY_ONLY),
            (),
        )

    def _read_prefix(self, connection: Connection) -> tuple[str | None, tuple[str, ...]]:
        rows = connection.execute(
            "SELECT generation, digest, owner_node FROM placement_link ORDER BY generation"
        )
        digests: list[str] = []
        head_host: str | None = None
        for expected, row in enumerate(object_sequence(rows.fetchall())):
            match row:
                case (int() as generation, str() as digest, str() as host) if (
                    generation == expected
                ):
                    digests.append(digest)
                    head_host = host
                case _:
                    raise PeerContractError(
                        "accepted placement is missing a generation or is malformed"
                    )
        return head_host, tuple(digests)

    def _write_update(
        self,
        connection: Connection,
        current: AuthorityState,
        update: AuthorityUpdate | None,
        chain: Sequence[PlacementLink],
    ) -> None:
        if update is None:
            return
        with atomic_authority_write(connection):
            for link in chain[len(current.placement.digests) :]:
                payload = link.signing_bytes()
                _ = connection.execute(
                    "INSERT INTO placement_link "
                    "(generation, digest, owner_node, payload, signature, evidence_digest) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        link.generation,
                        link.digest(),
                        link.host_node,
                        payload,
                        link.signature,
                        body_digest(payload + link.signature),
                    ),
                )
            _ = connection.execute(
                "UPDATE owner_authority SET generation = ?, status = ? WHERE singleton = 1",
                (update.placement.generation, update.status.value),
            )

    def _require_transaction(self, connection: Connection) -> None:
        if not connection.in_transaction:
            raise PeerContractError("agent authority requires an open write transaction")
