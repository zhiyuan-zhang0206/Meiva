from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection, sqlite_version_info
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
from base.db.sqlite.write import read_transaction, verify_sqlite_version, write_transaction
from scripts.data_plane_ops.authority_conversion.manifests import manifest_bytes, publish_manifest
from scripts.data_plane_ops.authority_conversion.native_source import (
    NativeImport,
    import_native,
    read_native_leaves,
    verify_native_rows,
)
from scripts.data_plane_ops.authority_conversion.placement_input import (
    PlacementInputs,
    VerifiedOrigins,
    stage_origin,
    verify_staged_origin,
)
from scripts.data_plane_ops.authority_conversion.plan import identity_for_row
from scripts.data_plane_ops.authority_conversion.provider_source import ProviderImport
from scripts.data_plane_ops.authority_conversion.provider_stage import (
    import_providers,
    verify_providers,
)
from scripts.data_plane_ops.authority_conversion.source import CutError, FrozenCut
from scripts.data_plane_ops.authority_conversion.staging_path import (
    StagingDatabase,
    StagingDirectory,
    staging_database,
    staging_directory,
)

_SCOPE_MANIFEST = "scope.json"
_RESULT_MANIFEST = "receipt.json"


@dataclass(frozen=True, slots=True)
class PublicationStage:
    cluster_id: str
    local_node: str
    darwin: bool
    timeout_s: float
    placement_inputs: PlacementInputs | None = None
    claude_records: Path | None = None
    native_checkpoints: bool = False


@dataclass(frozen=True, slots=True)
class _AgentImport:
    agent: UUID
    alias: int
    publications: list[StoredPublication]
    publication_digests: list[str]
    seen_id: int
    seen_digest: str | None
    providers: list[ProviderImport] | None
    native: NativeImport | None


def _agent_imports(
    cut: FrozenCut,
    publications: dict[str, StoredPublication],
    providers: dict[int, list[ProviderImport]] | None,
    native: dict[int, NativeImport] | None,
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
                None if providers is None else providers.get(row.agent_id, []),
                None if native is None else native[row.agent_id],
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
    if expected.providers is not None:
        verify_providers(conn, expected.providers)
    if expected.native is not None:
        verify_native_rows(conn, expected.native)
    actual = read_publications(conn, limit=len(expected.publications) + 1)
    if actual != expected.publications:
        raise CutError("publication ledger readback differs from the source")
    state = read_state(conn)
    if state.seen_id != expected.seen_id or state.manual_unread_revision is not None:
        raise CutError(f"agent_publication_seen ({expected.alias},): readback differs from source")
    return actual


def _read_agent(
    stage: PublicationStage,
    *,
    database: StagingDatabase,
    authority: AgentAuthorityStore,
    expected: _AgentImport,
    origin: PlacementLink | None,
) -> tuple[list[StoredPublication], list[tuple[str, str]]]:
    with read_transaction(
        database.path, timeout_s=stage.timeout_s, verify_path=database.verify
    ) as conn:
        observed = _verify(conn, authority=authority, expected=expected, origin=origin)
        native_leaves = [] if expected.native is None else read_native_leaves(conn, expected.native)
    return observed, native_leaves


def _stage_agent(
    stage: PublicationStage,
    *,
    root: StagingDirectory,
    expected: _AgentImport,
    origins: VerifiedOrigins | None,
    completed: bool,
) -> tuple[list[StoredPublication], list[tuple[str, str]]]:
    authority = AgentAuthorityStore(stage.cluster_id, expected.agent, stage.local_node)
    origin = None if origins is None else origins.links[expected.agent]
    step = "open staging database"
    try:
        with (
            staging_directory(
                Path(str(expected.agent)), parent=root, create=not completed
            ) as directory,
            staging_database(directory, create=not completed) as database,
        ):
            if not completed:
                step = "authority"
                with write_transaction(
                    database.path,
                    darwin=stage.darwin,
                    timeout_s=stage.timeout_s,
                    verify_path=database.verify,
                ) as conn:
                    stage_origin(conn, authority=authority, origins=origins)
                    step = "agent_publications"
                    ensure_publication_schema(conn)
                    _ = import_publications(conn, expected.publications)
                    step = f"agent_publication_seen ({expected.alias},)"
                    import_seen_position(
                        conn, seen_id=expected.seen_id, latest_delivery_id=latest_publication_id
                    )
                    if expected.providers is not None:
                        step = "runtime_record_bindings"
                        import_providers(conn, expected.providers)
                    if expected.native is not None:
                        step = "native checkpoints"
                        import_native(conn, expected.native)
                    step = "reconcile before commit"
                    _ = _verify(conn, authority=authority, expected=expected, origin=origin)
            step = "reopen and reconcile"
            observed, native_leaves = _read_agent(
                stage, database=database, authority=authority, expected=expected, origin=origin
            )
            if not completed:
                os.fsync(directory.fd)
                os.fsync(root.fd)
    except PublicationKeyConflictError as error:
        raise CutError(
            f"agent {expected.alias}, agent_publications ({error.publication_id},): {error}"
        ) from error
    except (OSError, RuntimeError, SQLiteError, ValueError) as error:
        raise CutError(f"agent {expected.alias}, {step}: {error}") from error
    return observed, native_leaves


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
    providers: dict[int, list[ProviderImport]] | None,
    native: dict[int, NativeImport] | None,
) -> None:
    scope_data: dict[str, object] = {
        "version": 1,
        "source_sha256": cut.sha256,
        "cluster_id": stage.cluster_id,
        "local_node": stage.local_node,
    }
    if origins is not None:
        scope_data["placement_plan_sha256"] = origins.plan_sha256
    if providers is not None:
        scope_data["provider_records"] = "claude_code"
    if native is not None:
        scope_data["native_checkpoints"] = True
    scope = manifest_bytes(scope_data)
    imports = _agent_imports(cut, publications, providers, native)
    if imports:
        verify_sqlite_version(sqlite_version_info)
    with (
        staging_directory(staging_dir) as staging,
        staging_directory(Path("publication-stage"), parent=staging, create=True) as stage_dir,
    ):
        publish_manifest(stage_dir.path / _SCOPE_MANIFEST, scope)
        os.fsync(staging.fd)
        receipt_path = stage_dir.path / _RESULT_MANIFEST
        completed = receipt_path.exists()
        with staging_directory(
            Path("agents"), parent=stage_dir, create=not completed
        ) as agents_dir:
            if not completed:
                os.fsync(stage_dir.fd)
            receipts = _agent_receipts(
                stage, root=agents_dir, imports=imports, origins=origins, completed=completed
            )
            agents_dir.verify()
        payload: dict[str, object] = {
            "version": 1,
            "scope_sha256": sha256(scope).hexdigest(),
            "agents": receipts,
        }
        publish_manifest(receipt_path, manifest_bytes(payload))


def _agent_receipts(
    stage: PublicationStage,
    *,
    root: StagingDirectory,
    imports: list[_AgentImport],
    origins: VerifiedOrigins | None,
    completed: bool,
) -> list[dict[str, object]]:
    receipts: list[dict[str, object]] = []
    for expected in imports:
        observed, native_leaves = _stage_agent(
            stage, root=root, expected=expected, origins=origins, completed=completed
        )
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
        if expected.providers is not None:
            receipt["provider_bindings"] = [
                {
                    "binding_id": str(item.binding.batch.binding_id),
                    "binding_source_sha256": item.binding_digest,
                    "watermark_source_sha256": item.watermark_digest,
                    "locator_count": len(item.binding.batch.locators),
                    "event_source_sha256": item.event_digests,
                }
                for item in expected.providers
            ]
        if expected.native is not None:
            receipt["native_checkpoints"] = {
                "thread_id": expected.native.thread_id,
                "source_rows": {
                    table: {"count": len(digests), "sha256": digests}
                    for table, digests in expected.native.source_digests.items()
                },
                "cold_read_leaves": native_leaves,
            }
        receipts.append(receipt)
    return receipts
