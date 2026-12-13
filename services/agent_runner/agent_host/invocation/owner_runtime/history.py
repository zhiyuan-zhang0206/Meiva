import os
import stat
from collections.abc import Mapping, Sequence
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection, Error
from typing import Annotated, Literal, TypedDict
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from base.agents.to_user.delivery.read_state import read_state
from base.cluster.authority.peer_contract.placement import PlacementLink
from base.cluster.authority.peer_contract.trust import body_digest
from base.host.boundary.untyped import object_of, object_sequence
from base.paths.private_dir import foreign_owned
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites

from .config import HexKey
from .history_references import HistoryReferences, ReferenceManifest

_MAX_RECEIPT_BYTES = 1024 * 1024


class HistoryEvidenceUnavailableError(RuntimeError): ...


class _NativeResume(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    checkpoint_id: Annotated[str, Field(min_length=1, max_length=256, pattern=r"^\S+$")]
    head_sha256: HexKey
    source_inventory_sha256: HexKey
    absence_keys_sha256: HexKey


class _Receipt(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    version: Literal[1]
    agent_uuid: UUID
    alias: Annotated[int, Field(gt=0)]
    owner: str
    status: Literal["inactive_reconciled"]
    scope_sha256: HexKey
    origin_sha256: HexKey
    source_counts: dict[str, Annotated[int, Field(ge=0)]]
    native_resume: _NativeResume | None = None


class _SourcePublication(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    id: int
    agent_id: int
    source_key: str
    content: str | None
    runtime_source_key: str | None
    created_at: datetime
    mode: Literal["naive", "prefix", "sdk"] | None = None


class HistoryEntry(TypedDict):
    publication_id: str
    created_at: str
    content: str | None
    reply_unavailable: bool
    seen: bool


def read_history(
    writes: OwnerLocalWrites,
    receipts: Mapping[UUID, str],
    agent: UUID,
    *,
    after_id: int,
    limit: int,
    euid: int,
    reference_digest: str | None = None,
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
        )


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
) -> list[HistoryEntry]:
    if not conn.in_transaction or not chain:
        raise HistoryEvidenceUnavailableError(
            "history needs a committed agent read snapshot and placement"
        )
    try:
        receipt = _verified_receipt(conn, receipt_path, agent, chain, digest, euid=euid)
        references = _references(
            conn, receipt_path, receipt, digest, reference_digest, chain, euid=euid
        )
        seen = read_state(conn).seen_id
        return [
            _present_row(conn, row, seen=seen, alias=receipt.alias, references=references)
            for row in _read_rows(conn, after_id=after_id, limit=limit)
        ]
    except (OSError, ValueError, Error) as exc:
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
    receipt: _Receipt,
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
    raw = _read_receipt(receipt_path, euid=euid)
    if len(raw) > _MAX_RECEIPT_BYTES or sha256(raw).hexdigest() != digest:
        raise ValueError("migration receipt does not match the configured digest")
    receipt = _Receipt.model_validate_json(raw)
    origin = chain[0]
    if (
        receipt.agent_uuid != agent
        or receipt.owner != origin.owner_node
        or receipt.origin_sha256 != body_digest(origin.signing_bytes() + origin.signature)
        or object_of(conn.execute("SELECT scope FROM legacy_offline_scope").fetchall)
        != [(receipt.scope_sha256,)]
    ):
        raise ValueError("migration receipt does not match the committed agent origin and scope")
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
