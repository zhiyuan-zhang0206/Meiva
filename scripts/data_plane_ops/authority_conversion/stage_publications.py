from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.to_user.delivery.read_state import import_seen_position, read_state
from base.agents.to_user.delivery.sqlite_store import (
    PublicationKeyConflictError,
    StoredPublication,
    ensure_publication_schema,
    import_publications,
    latest_publication_id,
    read_publications,
)
from base.cluster.authority.peer_contract.placement import PlacementLink
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.db.sqlite.write import write_transaction
from base.host.atomic_io import fsync_parent
from base.host.private_storage import private_file_problem
from base.paths.private_dir import ensure_private_dir
from scripts.data_plane_ops.authority_conversion.manifests import manifest_bytes, publish_manifest
from scripts.data_plane_ops.authority_conversion.placement_input import (
    PlacementInputs,
    VerifiedOrigins,
    stage_origin,
    verify_staged_origin,
)
from scripts.data_plane_ops.authority_conversion.plan import identity_for_row
from scripts.data_plane_ops.authority_conversion.source import CutError, FrozenCut

_SCOPE_MANIFEST = "scope.json"
_RESULT_MANIFEST = "receipt.json"


@dataclass(frozen=True, slots=True)
class PublicationStage:
    cluster_id: str
    local_node: str
    darwin: bool
    timeout_s: float
    placement_inputs: PlacementInputs | None = None


@dataclass(frozen=True, slots=True)
class _AgentImport:
    agent: UUID
    alias: int
    publications: list[StoredPublication]
    publication_digests: list[str]
    seen_id: int
    seen_digest: str | None


def _agent_imports(
    cut: FrozenCut, publications: dict[str, StoredPublication]
) -> list[_AgentImport]:
    ledgers: dict[int, list[tuple[StoredPublication, str]]] = defaultdict(list)
    seen: dict[int, tuple[int, str]] = {}
    for row in cut.rows:
        if row.table == "agent_publications":
            ledgers[row.agent_id].append((publications[row.digest], row.digest))
        elif row.table == "agent_publication_seen":
            seen[row.agent_id] = (row.integer("seen_id", minimum=0), row.digest)
    agents: list[_AgentImport] = []
    identities = (row for row in cut.rows if row.table == "agents")
    for row in sorted(identities, key=lambda item: item.agent_id):
        ledger = sorted(ledgers[row.agent_id], key=lambda pair: pair[0].id)
        seen_id, digest = seen.get(row.agent_id, (0, None))
        agents.append(
            _AgentImport(
                identity_for_row(cut, row).agent_uuid,
                row.agent_id,
                [publication for publication, _ in ledger],
                [digest for _, digest in ledger],
                seen_id,
                digest,
            )
        )
    return agents


def _verify(
    conn: Connection,
    *,
    authority: AgentAuthorityStore,
    expected: _AgentImport,
    origin: PlacementLink | None,
) -> list[StoredPublication]:
    verify_staged_origin(conn, authority=authority, origin=origin)
    actual = read_publications(conn, limit=len(expected.publications) + 1)
    if actual != expected.publications:
        raise CutError("publication ledger readback differs from the source")
    state = read_state(conn)
    if state.seen_id != expected.seen_id or state.manual_unread_revision is not None:
        raise CutError(f"agent_publication_seen ({expected.alias},): readback differs from source")
    return actual


def _destination(database: Path) -> None:
    for path in (database, database.with_suffix(".db-wal"), database.with_suffix(".db-shm")):
        problem = private_file_problem(path)
        if problem is not None:
            raise CutError(f"staging file {path.name} {problem}")
        if path.exists() and path.stat().st_nlink != 1:
            raise CutError(f"staging file {path.name} is shared by multiple names")


def _write_agent(
    stage: PublicationStage,
    *,
    root: Path,
    expected: _AgentImport,
    origins: VerifiedOrigins | None,
) -> list[StoredPublication]:
    authority = AgentAuthorityStore(stage.cluster_id, expected.agent, stage.local_node)
    database = ensure_private_dir(root / str(expected.agent)) / "agent.db"
    _destination(database)
    origin = None if origins is None else origins.links[expected.agent]
    step = "authority"
    try:
        with write_transaction(database, darwin=stage.darwin, timeout_s=stage.timeout_s) as conn:
            stage_origin(conn, authority=authority, origins=origins)
            step = "agent_publications"
            ensure_publication_schema(conn)
            _ = import_publications(conn, expected.publications)
            step = f"agent_publication_seen ({expected.alias},)"
            import_seen_position(
                conn, seen_id=expected.seen_id, latest_delivery_id=latest_publication_id
            )
            step = "reconcile before commit"
            _ = _verify(conn, authority=authority, expected=expected, origin=origin)
        step = "reopen and reconcile"
        with write_transaction(database, darwin=stage.darwin, timeout_s=stage.timeout_s) as conn:
            observed = _verify(conn, authority=authority, expected=expected, origin=origin)
        fsync_parent(database)
        fsync_parent(database.parent)
    except PublicationKeyConflictError as error:
        raise CutError(
            f"agent {expected.alias}, agent_publications ({error.publication_id},): {error}"
        ) from error
    except (OSError, RuntimeError, SQLiteError, ValueError) as error:
        raise CutError(f"agent {expected.alias}, {step}: {error}") from error
    return observed


def _publication_digest(rows: list[StoredPublication]) -> str:
    facts = [
        {
            "id": row.id,
            "source_key": row.source_key,
            "mode": row.mode,
            "created_at": row.created_at.isoformat(),
            "runtime_source_key": (
                None if row.runtime_source_key is None else row.runtime_source_key.hex()
            ),
            "content": row.content,
            "suggestions": row.suggestions,
        }
        for row in rows
    ]
    return sha256(manifest_bytes({"publications": facts})).hexdigest()


def stage_publications(
    cut: FrozenCut,
    *,
    staging_dir: Path,
    stage: PublicationStage,
    publications: dict[str, StoredPublication],
    origins: VerifiedOrigins | None,
) -> None:
    stage_dir = ensure_private_dir(staging_dir / "publication-stage")
    scope_data: dict[str, object] = {
        "version": 1,
        "source_sha256": cut.sha256,
        "cluster_id": stage.cluster_id,
        "local_node": stage.local_node,
    }
    if origins is not None:
        scope_data["placement_plan_sha256"] = origins.plan_sha256
    scope = manifest_bytes(scope_data)
    publish_manifest(stage_dir / _SCOPE_MANIFEST, scope)
    fsync_parent(stage_dir)
    agents_dir = ensure_private_dir(stage_dir / "agents")
    fsync_parent(agents_dir)
    receipts: list[dict[str, object]] = []
    for expected in _agent_imports(cut, publications):
        observed = _write_agent(stage, root=agents_dir, expected=expected, origins=origins)
        receipt: dict[str, object] = {
            "agent_uuid": str(expected.agent),
            "legacy_alias": expected.alias,
            "publication_count": len(observed),
            "publication_source_digests": expected.publication_digests,
            "publication_destination_sha256": _publication_digest(observed),
            "seen_id": expected.seen_id,
            "seen_source_sha256": expected.seen_digest,
        }
        if origins is not None:
            receipt["origin_evidence_sha256"] = origins.evidence_sha256(expected.agent)
        receipts.append(receipt)
    payload: dict[str, object] = {
        "version": 1,
        "scope_sha256": sha256(scope).hexdigest(),
        "agents": receipts,
    }
    publish_manifest(stage_dir / _RESULT_MANIFEST, manifest_bytes(payload))
