import os
import stat
from collections.abc import Mapping, Sequence
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection, Error
from typing import Annotated, Literal, TypedDict
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from base.agents.to_user.delivery.read_state import read_state
from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.placement import (
    LinkKind,
    PlacementLink,
    PlacementPrefix,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    body_digest,
    canonical_json,
)
from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of, object_sequence
from base.paths.private_dir import foreign_owned
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites

from .config import DirectoryFacts, HexKey
from .history_references import HistoryReferences, ReferenceManifest

_MAX_RECEIPT_BYTES = 1024 * 1024
_DIRECTORY_ONLY_BLOCKERS = frozenset(
    {
        "blocked:legacy_harness_unsupported",
        "blocked:legacy_provider_resume_requires_runtime_binding",
        "blocked:legacy_runtime_config_requires_owner_consumer",
        "blocked:legacy_runtime_event_stream_not_installed",
        "blocked:missing_original_workspace_inventory",
        "blocked:provider_binding_has_no_verified_copy",
        "blocked:provider_binding_missing_record_seal",
        "blocked:provider_binding_missing_session",
        "blocked:provider_locator_imported_timeline_stream_not_installed",
        "blocked:publication_reference_timeline_readback_unavailable",
    }
)


class HistoryEvidenceUnavailableError(RuntimeError): ...


class _NativeResume(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    checkpoint_id: Annotated[str, Field(min_length=1, max_length=256, pattern=r"^\S+$")]
    head_sha256: HexKey
    source_inventory_sha256: HexKey
    absence_keys_sha256: HexKey


class _ReceiptScope(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    version: Literal[1]
    agent_uuid: UUID
    alias: Annotated[int, Field(gt=0)]
    owner: str
    scope_sha256: HexKey
    origin_sha256: HexKey


class _HistorySource(_ReceiptScope):
    source_counts: dict[str, Annotated[int, Field(ge=0)]]


class _Receipt(_HistorySource):
    status: Literal["inactive_reconciled"]
    native_resume: _NativeResume | None = None


class _BlockedSource(_HistorySource):
    status: Literal["inactive_blocked"]
    read_only_archive: Literal[False]


class BlockedHistoryReceipt(_ReceiptScope):
    model_config = ConfigDict(strict=True, extra="forbid")

    migration_receipt_sha256: HexKey
    publication_facts: dict[Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")], HexKey]


class _DirectoryReceipt(_ReceiptScope):
    status: Literal["inactive_blocked", "inactive_reconciled"]
    read_only_archive: bool
    blockers: tuple[str, ...]
    inbox_count: Annotated[int, Field(ge=0)]


class _SourcePublication(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    id: int
    agent_id: int
    source_key: str
    content: str | None
    runtime_source_key: str | None
    created_at: datetime
    mode: Literal["naive", "prefix", "sdk"] | None = None


class _SourceAgent(BaseModel):
    model_config = ConfigDict(strict=True)

    id: int
    label: str | None


class _SourceAgentMeta(BaseModel):
    model_config = ConfigDict(strict=True)

    id: int
    display_to_user: bool
    spawner: str
    last_active_at: AwareDatetime | None
    spawned_at: AwareDatetime
    machine: str | None


class HistoryEntry(TypedDict):
    publication_id: str
    created_at: str
    content: str | None
    reply_unavailable: bool
    seen: bool


def read_verified_directory_facts(
    conn: Connection,
    directory: Path,
    agent: UUID,
    chain: Sequence[PlacementLink],
    digest: str,
    source_digest: str,
    *,
    alias: int,
    euid: int,
    directory_only: bool,
) -> DirectoryFacts:
    receipt = _verified_scope(
        conn,
        directory / "migration-receipt.json",
        agent,
        chain,
        digest,
        euid=euid,
        decode=_DirectoryReceipt,
    )
    _require_directory_mode(receipt, alias, directory_only=directory_only)
    raw, source_hash = _directory_source(conn, alias, "agents")
    metadata, metadata_hash = _directory_source(conn, alias, "agents_meta")
    if (
        body_digest(canonical_json({"agents": source_hash, "agents_meta": metadata_hash}))
        != source_digest
    ):
        raise ValueError("directory facts do not match the approved source digest")
    original = _SourceAgent.model_validate_json(raw)
    meta = _SourceAgentMeta.model_validate_json(metadata)
    if original.id != alias or meta.id != alias:
        raise ValueError("directory source contains another Agent number")
    if directory_only and not meta.machine:
        raise ValueError("directory-only metadata lacks the original machine")
    return DirectoryFacts(
        label=original.label,
        spawner=meta.spawner,
        display_to_user=meta.display_to_user,
        last_active_at=meta.last_active_at or meta.spawned_at,
        original_machine=meta.machine if directory_only else None,
    )


def _require_directory_mode(
    receipt: _DirectoryReceipt, alias: int, *, directory_only: bool
) -> None:
    if receipt.alias != alias:
        raise ValueError("imported directory facts do not match the signed Agent number")
    if not directory_only and (
        receipt.read_only_archive or receipt.status != "inactive_reconciled"
    ):
        raise ValueError("this frozen Agent metadata requires directory-only custody")
    if directory_only and (
        receipt.inbox_count or not set(receipt.blockers) <= _DIRECTORY_ONLY_BLOCKERS
    ):
        raise ValueError("directory-only migration has unproven or unresolved work")


def _directory_source(
    conn: Connection, alias: int, table: Literal["agents", "agents_meta"]
) -> tuple[str, str]:
    cursor = conn.execute(
        "SELECT source_json, source_sha256 FROM legacy_offline_facts "
        "WHERE source_table = ? AND source_key = json_array(?)",
        (table, alias),
    )
    match object_of(cursor.fetchall):
        case [(str() as source, str() as digest)]:
            body = b'{"table":"' + table.encode() + b'","row":' + source.encode() + b"}"
            if body_digest(body) == digest:
                return source, digest
        case _:
            pass
    raise ValueError("directory source is missing, ambiguous, or corrupt")


def read_history(
    writes: OwnerLocalWrites,
    receipts: Mapping[UUID, str],
    agent: UUID,
    *,
    after_id: int,
    limit: int,
    euid: int,
    reference_digest: str | None = None,
    blocked_history_digest: str | None = None,
    signed_alias: int | None = None,
) -> list[HistoryEntry]:
    digest = receipts.get(agent)
    if digest is None:
        return []
    with writes.local_history_snapshot(agent) as (conn, directory, chain):
        return read_verified_import(
            conn,
            directory / "migration-receipt.json",
            agent,
            chain,
            digest,
            after_id=after_id,
            limit=limit,
            euid=euid,
            reference_digest=reference_digest,
            blocked_history_digest=blocked_history_digest,
            signed_alias=signed_alias,
            trust=None if blocked_history_digest is None else _read_history_trust(writes),
        )


def _read_history_trust(writes: OwnerLocalWrites) -> ClusterTrust | None:
    node = writes.node
    try:
        with read_transaction(node.node_database, timeout_s=node.timeout_s) as conn:
            return node.membership.read(conn)
    except (OSError, ValueError, Error, PeerContractError) as exc:
        raise HistoryEvidenceUnavailableError(
            "blocked publication history trust is unavailable"
        ) from exc


def read_verified_import(
    conn: Connection,
    receipt_path: Path,
    agent: UUID,
    chain: Sequence[PlacementLink],
    digest: str,
    *,
    after_id: int,
    limit: int,
    euid: int,
    reference_digest: str | None = None,
    blocked_history_digest: str | None = None,
    signed_alias: int | None = None,
    trust: ClusterTrust | None = None,
) -> list[HistoryEntry]:
    if not conn.in_transaction or not chain:
        raise HistoryEvidenceUnavailableError(
            "history needs a committed agent read snapshot and placement"
        )
    try:
        receipt: _HistorySource
        if blocked_history_digest is None:
            receipt = _verified_receipt(conn, receipt_path, agent, chain, digest, euid=euid)
        else:
            receipt = _verified_blocked_receipt(
                conn,
                receipt_path,
                agent,
                chain,
                digest,
                blocked_history_digest=blocked_history_digest,
                alias=signed_alias,
                trust=trust,
                euid=euid,
            )
        references = _references(
            conn, receipt_path, receipt, digest, reference_digest, chain, euid=euid
        )
        seen = read_state(conn).seen_id
        return [
            _present_row(conn, row, seen=seen, alias=receipt.alias, references=references)
            for row in _read_rows(conn, after_id=after_id, limit=limit)
        ]
    except (OSError, ValueError, Error, PeerContractError) as exc:
        raise HistoryEvidenceUnavailableError(
            "imported publication history proof is unavailable"
        ) from exc


def verified_native_import_checkpoint(
    conn: Connection,
    directory: Path,
    agent: UUID,
    chain: Sequence[PlacementLink],
    digest: str,
    *,
    thread_id: int,
    euid: int,
) -> tuple[str, str]:
    receipt = _verified_receipt(
        conn, directory / "migration-receipt.json", agent, chain, digest, euid=euid
    )
    if receipt.alias != thread_id or receipt.native_resume is None:
        raise ValueError("Migration receipt has no verified Native checkpoint for this thread")
    return receipt.native_resume.checkpoint_id, receipt.native_resume.head_sha256


def _read_receipt(path: Path, *, euid: int) -> bytes:
    handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(handle, "rb") as opened:
        metadata = os.fstat(opened.fileno())
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_mode & 0o077
            or foreign_owned(metadata, euid=euid)
        ):
            raise ValueError(
                "migration receipt must be a private regular file owned by the node account"
            )
        return opened.read(_MAX_RECEIPT_BYTES + 1)


def _references(
    conn: Connection,
    receipt_path: Path,
    receipt: _ReceiptScope,
    digest: str,
    reference_digest: str | None,
    chain: Sequence[PlacementLink],
    *,
    euid: int,
) -> HistoryReferences | None:
    if reference_digest is None or len(chain) != 1:
        return None
    try:
        raw = _read_receipt(receipt_path.with_name("migration-references.json"), euid=euid)
        if len(raw) > _MAX_RECEIPT_BYTES or sha256(raw).hexdigest() != reference_digest:
            return None
        manifest = ReferenceManifest.model_validate_json(raw)
        if (manifest.agent_uuid, manifest.migration_receipt_sha256) != (receipt.agent_uuid, digest):
            return None
        return HistoryReferences.open(
            conn, manifest, alias=receipt.alias, node=receipt.owner, euid=euid
        )
    except (OSError, ValueError, Error):
        return None


def _verified_receipt(
    conn: Connection,
    receipt_path: Path,
    agent: UUID,
    chain: Sequence[PlacementLink],
    digest: str,
    *,
    euid: int,
) -> _Receipt:
    receipt = _verified_scope(conn, receipt_path, agent, chain, digest, euid=euid, decode=_Receipt)
    published = object_of(
        conn.execute("""
        SELECT count(*) FROM legacy_offline_facts AS f
        JOIN agent_publications AS p ON f.source_key = json_array(p.id)
        WHERE f.source_table = 'agent_publications'
        """).fetchone
    )
    if published != (receipt.source_counts.get("agent_publications", 0),):
        raise ValueError("migration receipt does not match the imported publication count")
    return receipt


def _verified_blocked_receipt(
    conn: Connection,
    original: Path,
    agent: UUID,
    chain: Sequence[PlacementLink],
    digest: str,
    *,
    blocked_history_digest: str,
    alias: int | None,
    trust: ClusterTrust | None,
    euid: int,
) -> _BlockedSource:
    if trust is None or alias is None:
        raise ValueError("blocked history requires live membership and a signed alias")
    receipt = _verified_scope(
        conn, original, agent, chain, digest, euid=euid, decode=_BlockedSource
    )
    _require_inactive_origin(conn, agent, chain, receipt.owner, trust)
    approval = _verified_scope(
        conn,
        original.with_name("blocked-history-receipt.json"),
        agent,
        chain,
        blocked_history_digest,
        euid=euid,
        decode=BlockedHistoryReceipt,
    )
    if (approval.alias, receipt.alias, approval.migration_receipt_sha256) != (alias, alias, digest):
        raise ValueError("blocked history receipt differs from the signed alias and migration")
    _verify_publication_inventory(
        conn, approval, receipt.source_counts.get("agent_publications", 0)
    )
    return receipt


def _require_inactive_origin(
    conn: Connection, agent: UUID, chain: Sequence[PlacementLink], owner: str, trust: ClusterTrust
) -> None:
    if len(chain) != 1 or chain[0].kind is not LinkKind.ORIGIN:
        raise ValueError("blocked history requires the original signed Agent placement")
    _ = trust.require_active(owner)
    authority = AgentAuthorityStore(trust.cluster_id, agent, owner)
    state, stored = authority.read_placement_evidence(conn)
    verified = verify_placement_chain(
        trust, held=PlacementPrefix(trust.cluster_id, agent), chain=chain
    )
    if (
        stored != tuple(chain)
        or state.status is not AuthorityStatus.RELINQUISHED
        or state.placement != verified
    ):
        raise ValueError("blocked history requires an inactive original owner database")


def _verify_publication_inventory(
    conn: Connection, approval: BlockedHistoryReceipt, source_count: int
) -> None:
    observed: dict[str, str] = {}
    rows = object_sequence(
        conn.execute("""
        SELECT p.id, f.source_sha256 FROM legacy_offline_facts AS f
        JOIN agent_publications AS p ON f.source_key = json_array(p.id)
        WHERE f.source_table = 'agent_publications'
        """).fetchall()
    )
    for row in rows:
        match row:
            case (int() as publication, str() as digest) if str(publication) not in observed:
                observed[str(publication)] = digest
            case _:
                raise ValueError("blocked history publication inventory is malformed")
    if observed != approval.publication_facts or len(observed) != source_count:
        raise ValueError("blocked history inventory differs from the frozen publication set")


def _verified_scope[Receipt: _ReceiptScope](
    conn: Connection,
    receipt_path: Path,
    agent: UUID,
    chain: Sequence[PlacementLink],
    digest: str,
    *,
    euid: int,
    decode: type[Receipt],
) -> Receipt:
    if not conn.in_transaction or not chain:
        raise ValueError("migration proof needs a committed Agent snapshot and placement")
    raw = _read_receipt(receipt_path, euid=euid)
    if len(raw) > _MAX_RECEIPT_BYTES or sha256(raw).hexdigest() != digest:
        raise ValueError("migration receipt does not match the configured digest")
    receipt = decode.model_validate_json(raw)
    origin = chain[0]
    if (
        receipt.agent_uuid != agent
        or receipt.owner != origin.owner_node
        or receipt.origin_sha256 != body_digest(origin.signing_bytes() + origin.signature)
        or object_of(conn.execute("SELECT scope FROM legacy_offline_scope").fetchall)
        != [(receipt.scope_sha256,)]
    ):
        raise ValueError("migration receipt does not match the committed agent origin and scope")
    return receipt


def _read_rows(conn: Connection, *, after_id: int, limit: int) -> Sequence[object]:
    return object_sequence(
        conn.execute(
            """
        SELECT p.id, p.created_at, p.source_key, p.content, p.runtime_source_key, p.mode,
               f.source_sha256, f.source_json
        FROM agent_publications AS p
        JOIN legacy_offline_facts AS f ON f.source_key = json_array(p.id)
        WHERE f.source_table = 'agent_publications' AND p.id > ?
        ORDER BY p.id LIMIT ?
        """,
            (after_id, limit),
        ).fetchall()
    )


def _present_row(
    conn: Connection, row: object, *, seen: int, alias: int, references: HistoryReferences | None
) -> HistoryEntry:
    match row:
        case (
            int() as publication_id,
            str() as created,
            str() as key,
            (str() | None) as content,
            (bytes() | None) as runtime_key,
            str() as mode,
            str() as digest,
            str() as source,
        ):
            publication = _verified_publication(
                publication_id, created, key, content, runtime_key, source, digest, alias
            )
            text = publication.content
            if (
                text is None
                and references is not None
                and runtime_key is not None
                and publication.mode == mode
            ):
                text = references.reply(conn, publication_id, runtime_key, mode)
            return {
                "publication_id": str(publication_id),
                "created_at": created,
                "content": text,
                "reply_unavailable": text is None,
                "seen": publication_id <= seen,
            }
        case _:
            raise ValueError("migration publication evidence is malformed")


def _verified_publication(
    publication_id: int,
    created: str,
    key: str,
    content: str | None,
    runtime_key: bytes | None,
    source: str,
    digest: str,
    alias: int,
) -> _SourcePublication:
    body = b'{"table":"agent_publications","row":' + source.encode() + b"}"
    if sha256(body).hexdigest() != digest:
        raise ValueError("migration publication source digest differs")
    legacy = _SourcePublication.model_validate_json(source)
    expected_ref = None if runtime_key is None else f"\\x{runtime_key.hex()}"
    if (
        legacy.id,
        legacy.agent_id,
        legacy.source_key,
        legacy.content,
        legacy.runtime_source_key,
    ) != (
        publication_id,
        alias,
        key,
        content,
        expected_ref,
    ) or legacy.created_at != datetime.fromisoformat(created):
        raise ValueError("migration publication differs from its frozen source")
    return legacy
