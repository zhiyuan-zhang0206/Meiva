# meiva:link base/cluster/docs/peer-contract.md

from dataclasses import dataclass, field
from sqlite3 import Connection

from pydantic import ConfigDict, TypeAdapter, with_config
from typing_extensions import TypedDict

from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.sqlite_write import atomic_authority_write
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    MembershipDocument,
    MembershipRevision,
    NodeKey,
    PeerContractError,
    verify_membership,
)
from base.host.boundary.untyped import object_of, object_sequence

__all__ = ["MembershipLog"]


@with_config(ConfigDict(extra="forbid", strict=True))
class _SignedMembership(TypedDict):
    domain: str
    cluster: str
    version: int
    previous: str | None
    nodes: list[tuple[str, str]]
    revoked: list[str]
    user_read_state_ingress: list[str]


_SIGNED_MEMBERSHIP = TypeAdapter(_SignedMembership)


@dataclass(frozen=True, slots=True)
class MembershipLog:
    cluster_id: str
    operator_key: bytes = field(repr=False)
    genesis_digest: str

    def create_schema(self, connection: Connection) -> None:
        self._require_transaction(connection)
        _ = connection.execute("""
            CREATE TABLE IF NOT EXISTS membership_log (
                cluster_id TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version >= 1),
                digest TEXT NOT NULL,
                payload BLOB NOT NULL,
                signature BLOB NOT NULL,
                PRIMARY KEY (cluster_id, version)
            ) STRICT
        """)
        _ = connection.execute("""
            CREATE TABLE IF NOT EXISTS membership_head (
                cluster_id TEXT PRIMARY KEY NOT NULL,
                version INTEGER NOT NULL CHECK (version >= 1),
                digest TEXT NOT NULL
            ) STRICT
        """)

    def read(self, connection: Connection) -> ClusterTrust | None:
        self._require_transaction(connection)
        rows = connection.execute(
            "SELECT version, digest, payload, signature FROM membership_log "
            "WHERE cluster_id = ? ORDER BY version",
            (self.cluster_id,),
        )
        current: ClusterTrust | None = None
        for row in object_sequence(rows.fetchall()):
            match row:
                case (int() as version, str() as digest, bytes() as payload, bytes() as signature):
                    current = self._read_revision(version, digest, payload, signature, current)
                case _:
                    raise PeerContractError("stored membership revision is malformed")
        head_query = connection.execute(
            "SELECT version, digest FROM membership_head WHERE cluster_id = ?", (self.cluster_id,)
        )
        expected = None if current is None else (current.revision.version, current.revision.digest)
        if object_of(head_query.fetchone) != expected:
            raise PeerContractError("signed membership history does not match the committed head")
        return current

    def append(self, connection: Connection, document: MembershipDocument) -> None:
        current = self.read(connection)
        held = None if current is None else current.revision
        revision = self._verify(document, held).revision
        if revision == held:
            return
        with atomic_authority_write(connection):
            _ = connection.execute(
                "INSERT INTO membership_log (cluster_id, version, digest, payload, signature) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    self.cluster_id,
                    revision.version,
                    revision.digest,
                    document.signing_bytes(),
                    document.signature,
                ),
            )
            _ = connection.execute(
                "INSERT INTO membership_head (cluster_id, version, digest) VALUES (?, ?, ?) "
                "ON CONFLICT(cluster_id) DO UPDATE SET version = excluded.version, digest = excluded.digest",
                (self.cluster_id, revision.version, revision.digest),
            )

    def _read_revision(
        self,
        version: int,
        digest: str,
        payload: bytes,
        signature: bytes,
        current: ClusterTrust | None,
    ) -> ClusterTrust:
        signed = _SIGNED_MEMBERSHIP.validate_json(payload)
        document = MembershipDocument(
            cluster_id=signed["cluster"],
            version=signed["version"],
            previous_digest=signed["previous"],
            nodes=tuple(NodeKey(node, bytes.fromhex(key)) for node, key in signed["nodes"]),
            revoked=frozenset(signed["revoked"]),
            user_read_state_ingress=frozenset(signed["user_read_state_ingress"]),
            signature=signature,
        )
        held = None if current is None else current.revision
        accepted = self._verify(document, held)
        if (version, digest, payload) != (
            accepted.revision.version,
            accepted.revision.digest,
            document.signing_bytes(),
        ):
            raise PeerContractError("stored membership metadata does not match the signed document")
        return accepted

    def _verify(
        self, document: MembershipDocument, held: MembershipRevision | None
    ) -> ClusterTrust:
        trust = verify_membership(
            cluster_id=self.cluster_id,
            operator_key=self.operator_key,
            document=document,
            held=held,
            verify=verify_ed25519,
        )
        if held is None and trust.revision.digest != self.genesis_digest:
            raise PeerContractError("signed membership genesis does not match the pinned digest")
        return trust

    def _require_transaction(self, connection: Connection) -> None:
        if not connection.in_transaction:
            raise PeerContractError("membership log requires an open write transaction")
